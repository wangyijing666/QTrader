<script setup lang="ts">
defineOptions({ name: 'PlansPage' })
/**
 * 交易计划页（23-交易计划Workflow重构SPEC）
 *
 * 左侧：持仓列表
 * 右侧：单股交易计划结构化卡片 + K线图（标注止盈/止损/加仓价格）
 *
 * 数据源：MySQL trade_plan（GET /api/local/plans），主渲染不依赖 Markdown。
 * 生成流程：chatStore.sendMessage 识别意图 → TriggerFlow 预览 → 三态确认门 → 落库。
 * 确认结束后 PlansPage 自动刷新读取落库结果。
 *
 * 外部入口：`/plans?code=600756.SH` 可直接选中某只股票（「盘后复盘」页点明细行跳过来用，
 * spec 55 §2.6），使"复盘 → 计划"闭环可点击。
 */
import { ref, computed, onActivated, onDeactivated, watch, onUnmounted, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { getPortfolioSummary } from '@/api/account'
import { getPlanFlowEligibility, getPlans, updatePlanStatus } from '@/api/plans'
import type { PlanFlowEligibility } from '@/api/plans'
import { getRecentReviews } from '@/api/reviews'
import { useOperationStore } from '@/stores/operation'

const opStore = useOperationStore()
import { useChatStore } from '@/stores/chat'
import { useHoldingsStore } from '@/stores/holdings'
import PlansKlineChart from '@/components/chart/PlansKlineChart.vue'
import PlanReviewLine from '@/components/plans/PlanReviewLine.vue'
import PlanReviewHistory from '@/components/plans/PlanReviewHistory.vue'
import type { Position, PlanItem, PlanPreview, PlanReviewItem, PlanCondition } from '@/types'

const chatStore = useChatStore()
const holdingsStore = useHoldingsStore()
const route = useRoute()
let active = false
let scope = 0
let plansRequest = 0
let alertsRequest = 0

const positions = ref<Position[]>([])
const plans = ref<PlanItem[]>([])
const selectedCode = ref('')
const loadingPositions = ref(false)
const loadingPlans = ref(false)
const positionError = ref('')
const plansError = ref('')
const alertsError = ref('')
const savingStatus = ref(false)
const errMsg = ref('')
const flowEligibility = ref<PlanFlowEligibility | null>(null)
const klineRefreshKey = ref(0)  // K线图强制刷新计数器
const currentTime = ref(Date.now())

const selectedPos = computed<Position | null>(() =>
  positions.value.find(p => p.stock_code === selectedCode.value) || null,
)

const currentPlan = computed<PlanItem | null>(() => {
  if (!selectedCode.value) return null
  const plan = plans.value.find(p => p.stock_code === selectedCode.value)
  if (!plan) return null
  if (plan.status === 'active' && plan.expires_at &&
      Date.parse(plan.expires_at.replace(' ', 'T') + '+08:00') <= currentTime.value) {
    return { ...plan, status: 'expired' }
  }
  return plan
})

// 从 condition 末尾拆分 action 关键词（后端 _postprocess_plan_items 的前端镜像，长→短匹配）
const ACTION_KEYWORDS: [string, string][] = [
  ['强制止损清仓', '清仓'], ['全部清仓', '清仓'], ['无条件清仓', '清仓'],
  ['坚决清仓', '清仓'], ['市价清仓', '清仓'], ['立即清仓', '清仓'],
  ['止损清仓', '清仓'], ['清仓止损', '止损'], ['全部止损离场', '止损离场'],
  ['暂时不加仓', '暂不加仓'], ['可考虑小幅加仓', '加仓'], ['可小仓试探', '加仓'],
  ['再减剩余仓位', '减仓'], ['减仓剩余仓位的50%', '减仓50%'], ['分批减仓', '减仓'],
  ['分批回补', '回补'], ['减仓50%', '减仓50%'], ['减仓至', '减仓'],
  ['止盈卖出50%', '止盈50%'], ['减仓', '减仓'], ['清仓', '清仓'],
  ['止损', '止损'], ['止盈', '止盈'], ['加仓', '加仓'], ['回补', '回补'],
  ['持有', '持有'], ['观望', '观望'], ['继续持有', '持有'],
  ['暂无加仓计划', '暂无加仓计划'],
]
function splitConditionAction(text: string): [string, string] {
  if (!text) return [text, '']
  for (const [kw, label] of ACTION_KEYWORDS) {
    if (text.endsWith(kw)) {
      const cond = text.slice(0, -kw.length).replace(/[，,、\s]+$/, '')
      if (cond.length >= 2) return [cond, label]
    }
  }
  return [text, '']
}

function parsePlanJson(item: PlanItem | null) {
  if (!item) return null
  try {
    const raw = JSON.parse(item.plan_json || '{}') as Record<string, any>
    if (raw.conditions_version === 1 && item.plan_version_id) return raw as PlanPreview['plan']
    delete raw.conditions_version
    // 防御性处理：LLM 可能把数组序列化为字符串，或返回纯字符串数组
    for (const key of ['take_profit', 'stop_loss', 'add_plan']) {
      let val = raw[key]
      if (typeof val === 'string') {
        try { val = JSON.parse(val) } catch { val = [] }
      }
      if (!Array.isArray(val)) val = []
      raw[key] = val.map((item: any) => {
        if (typeof item === 'string') return { condition: item, action: '', type: '' }
        if (item && typeof item === 'object') return item
        return { condition: String(item ?? ''), action: '', type: '' }
      }).map((item: any) => {
        // 后处理：action 为空时从 condition 末尾拆分出 action
        if (!item.action) {
          const [cond, act] = splitConditionAction(item.condition || '')
          if (act) return { ...item, condition: cond, action: act }
        }
        return item
      })
    }
    return raw as PlanPreview['plan']
  }
  catch { return null }
}

const planDetail = computed(() => parsePlanJson(currentPlan.value))

// 计划状态徽标（28-spec）
const STATUS_META: Record<string, { label: string }> = {
  active: { label: '生效中' },
  executed: { label: '已执行' },
  cancelled: { label: '已作废' },
  expired: { label: '已过期' },
}

// 价格格式化函数：统一显示两位小数
function fmtPrice(v: number | undefined | null): string {
  if (v == null || isNaN(v)) return '--'
  return Number(v).toFixed(2)
}

// ── 实时价格距离计算 ──
function extractTargetPrice(item: PlanCondition): number | null {
  return currentPlan.value?.plan_version_id && planDetail.value?.conditions_version === 1 &&
    item.kind === 'price_threshold' && item.price ? Number(item.price) : null
}

const legacyCodes = computed(() => plans.value.filter(plan => plan.status === 'active' &&
  (!plan.plan_version_id || parsePlanJson(plan)?.conditions_version !== 1)
).map(plan => plan.stock_code))

const groups = [
  { key: 'take_profit', label: '止盈', color: 'green' },
  { key: 'stop_loss', label: '止损', color: 'red' },
  { key: 'add_plan', label: '加仓', color: 'orange' },
] as const

function calcDistance(currentPrice: number, targetPrice: number | null): { pct: number; label: string; color: string } {
  /** 计算现价到目标价的距离百分比 */
  if (!currentPrice || !targetPrice || currentPrice === 0) {
    return { pct: 0, label: '--', color: '#999' }
  }
  const pct = ((targetPrice - currentPrice) / currentPrice) * 100
  const sign = pct >= 0 ? '+' : ''
  return {
    pct,
    label: `${sign}${pct.toFixed(1)}%`,
    color: pct >= 0 ? '#e74c3c' : '#27ae60',  // 上涨红 / 下跌绿（A股习惯）
  }
}

// 实时价格（从持仓数据获取，页面刷新时更新）
const realtimePrice = computed(() => selectedPos.value?.last_price || 0)

// 周期刷新整份持仓，价格与成本、数量使用同一份账户快照。
let priceTimer: ReturnType<typeof setInterval> | null = null

const ACTION_META: Record<string, { label: string; color: string }> = {
  add: { label: '加仓', color: '#e74c3c' },
  hold: { label: '持有', color: '#f39c12' },
  reduce: { label: '减仓', color: '#2980b9' },
  stop_loss: { label: '止损', color: '#7f8c8d' },
}

// ── 告警历史（29-SPEC：今日触发的止盈/止损/加仓提醒） ──
const alerts = ref<any[]>([])
const monitor = ref<{ state: string; unavailable: Record<string, string> } | null>(null)
const ALERT_TYPE_META: Record<string, { label: string; color: string }> = {
  take_profit: { label: '止盈', color: '#2ecc71' },
  stop_loss: { label: '止损', color: '#e74c3c' },
  add_plan: { label: '加仓', color: '#f39c12' },
}
async function loadAlerts() {
  const current = scope
  const request = ++alertsRequest
  try {
    const r = await fetch('/api/local/plans/alerts?limit=20', { signal: AbortSignal.timeout(10000) })
    const j = await r.json()
    if (current !== scope || request !== alertsRequest) return
    if (r.ok === false || j?.code !== 200 || !Array.isArray(j?.data?.alerts)) {
      throw new Error(j?.msg || '今日提醒读取失败')
    }
    if (!holdingsStore.verifyAccountRevision(j.account_revision)) return
    alerts.value = j.data.alerts
    alertsError.value = ''
  } catch (e: any) {
    if (current === scope && request === alertsRequest) {
      alerts.value = []
      alertsError.value = e.message || '今日提醒读取失败'
    }
  }
}

async function loadMonitor() {
  const current = scope
  try {
    const r = await fetch('/api/local/plans/monitor/stats', { signal: AbortSignal.timeout(10000) })
    const data = await r.json()
    if (current === scope) monitor.value = data?.data ?? null
  } catch {
    if (current === scope) monitor.value = null
  }
}

const monitorNotice = computed(() => {
  const stats = monitor.value
  if (!stats) return ''
  if (stats.state === 'calendar_unavailable') return '交易日历不可核验，提醒暂停'
  if (stats.state === 'holdings_unavailable') return '持仓不可核验，提醒暂停'
  if (stats.state === 'unavailable') return '监控检查失败，暂不可判定'
  return stats.unavailable?.[selectedCode.value] || ''
})

// ── 数据加载 ──

async function loadPositions() {
  if (loadingPositions.value) return
  const current = scope
  loadingPositions.value = true
  try {
    const r = await getPortfolioSummary()
    if (current !== scope) return
    if (r.code !== 200 || !r.data) throw new Error(r.msg || '持仓读取失败')
    if (!holdingsStore.verifyAccountRevision(r.account_revision)) return
    if (r.data.positions_ok !== true || r.data.positions_verified !== true || !Array.isArray(r.data.positions)) {
      throw new Error('暂未核实持仓，请刷新账户连接后重试')
    }
    positions.value = r.data.positions
    positionError.value = ''
    if (!selectedCode.value && positions.value.length) selectedCode.value = positions.value[0].stock_code
  } catch (e: any) {
    if (current === scope) {
      positions.value = []
      positionError.value = e.response?.data?.msg || e.message || '持仓读取失败'
    }
  } finally {
    if (current === scope) loadingPositions.value = false
  }
}

async function loadPlans() {
  const current = scope
  const request = ++plansRequest
  loadingPlans.value = true
  try {
    const r = await getPlans({ status: 'all', limit: 200 })
    if (current !== scope || request !== plansRequest) return
    if (r.code !== 200 || !Array.isArray(r.data?.plans)) throw new Error(r.msg || '交易计划读取失败')
    if (!holdingsStore.verifyAccountRevision(r.account_revision)) return
    currentTime.value = Date.now()
    plans.value = r.data.plans.filter(p => p.status === 'active' || p.status === 'expired')
    plansError.value = ''
  } catch (e: any) {
    if (current === scope && request === plansRequest) {
      plans.value = []
      plansError.value = e.response?.data?.msg || e.message || '交易计划读取失败'
    }
  } finally {
    if (current === scope && request === plansRequest) loadingPlans.value = false
  }
}

// ── 盘后复盘（spec 55）：按 stock_code 贴回计划卡，形成"计划 → 次日复盘"闭环 ──
const reviews = ref<PlanReviewItem[]>([])

async function loadReviews() {
  const current = scope
  try {
    const r = await getRecentReviews(50)
    if (current === scope && r.code === 200) reviews.value = r.data?.reviews || []
  } catch {
    if (current === scope) reviews.value = []
  }
}

/** 优先贴回本版本的复盘，避免把上一版触及结果展示给当前计划。 */
const currentReview = computed<PlanReviewItem | null>(() => {
  const plan = currentPlan.value
  if (!plan) return null
  const matching = reviews.value.filter(review => review.stock_code === plan.stock_code)
  return matching.find(review => plan.plan_version_id
    ? review.versions?.some(version => version.plan_version_id === plan.plan_version_id)
    : !review.versions?.length) || null
})

// ── 计划状态流转（28-spec：active → executed/cancelled） ──

const canClosePlan = computed(() => {
  const plan = currentPlan.value
  return plan?.status === 'active' && plan.id > 0 &&
    (plan.plan_version_id === null || (Number.isInteger(plan.plan_version_id) && (plan.plan_version_id ?? 0) > 0))
})

async function changePlanStatus(status: 'executed' | 'cancelled') {
  const plan = currentPlan.value
  if (!plan || !canClosePlan.value || (plan.plan_version_id === undefined) || savingStatus.value) return
  if (status === 'cancelled' && !confirm(`确定作废 ${plan.stock_code} 的当前交易计划？作废后需重新生成才能继续获得操作指导。`)) return
  const current = scope
  savingStatus.value = true
  errMsg.value = ''
  try {
    const r = await updatePlanStatus(plan.stock_code, status, plan.plan_version_id, plan.id)
    if (current !== scope) return
    if (r.code !== 200) throw r
    await loadPlans()
  } catch (e: any) {
    if (current !== scope) return
    const response = e.response?.data || e
    if (response.code === 409 && response.data?.reason_code === 'plan_version_conflict') {
      plans.value = plans.value.filter(value => value.stock_code !== plan.stock_code)
      await loadPlans()
      if (current === scope) errMsg.value = response.msg || '计划已更新，请核对最新版本'
    } else {
      errMsg.value = response.msg || response.message || '计划状态更新失败'
    }
  } finally {
    if (current === scope) savingStatus.value = false
  }
}

// ── TriggerFlow 生成 + 刷新 ──

async function loadEligibility() {
  const current = scope
  try {
    const r = await getPlanFlowEligibility()
    if (current === scope) flowEligibility.value = r.code === 200 ? r.data : null
  } catch {
    if (current === scope) flowEligibility.value = null
  }
}

async function doGenerate() {
  if (!selectedCode.value) return
  if (flowEligibility.value && !flowEligibility.value.eligible) {
    errMsg.value = flowEligibility.value.reasons.join('；')
    return
  }
  const stockName = selectedPos.value?.stock_name || selectedCode.value
  try {
    await chatStore.sendMessage(`帮我生成${stockName}(${selectedCode.value})的交易计划`)
  } catch (e: any) { errMsg.value = '发送失败: ' + (e.message || '') }
}

// AI 对话结束后自动刷新 plans
let lastStreamState = false
const unwatch = watch(() => chatStore.streaming, async (now) => {
  if (active && lastStreamState === true && now === false) {
    await Promise.all([loadPlans(), loadReviews()])
    // 等待DOM更新完成后，强制K线图重新渲染
    await nextTick()
    klineRefreshKey.value++
  }
  lastStreamState = now
})

watch(selectedCode, () => { errMsg.value = '' })
watch(() => chatStore.planFlowBusy, async (busy, wasBusy) => {
  if (active && wasBusy && !busy) {
    await Promise.all([loadPlans(), loadEligibility()])
    klineRefreshKey.value++
  }
})

/** 停止实时价格刷新定时器（幂等） */
function stopPriceTimer() {
  if (priceTimer) { clearInterval(priceTimer); priceTimer = null }
}

function reloadPage() {
  return Promise.all([loadPositions(), loadPlans(), loadAlerts(), loadReviews(), loadEligibility(), loadMonitor()])
}

function invalidateReads() {
  ++scope
  loadingPositions.value = loadingPlans.value = savingStatus.value = false
}

watch(() => holdingsStore.accountVersion, () => {
  invalidateReads()
  positions.value = plans.value = alerts.value = reviews.value = []
  flowEligibility.value = monitor.value = null
  positionError.value = plansError.value = alertsError.value = errMsg.value = ''
  selectedCode.value = ''
  if (active) void reloadPage()
}, { flush: 'sync' })

onActivated(async () => {
  active = true
  const opId = opStore.start('正在加载交易计划', 'ui')
  const q = route.query.code
  if (typeof q === 'string' && q) selectedCode.value = q
  if (!priceTimer) priceTimer = setInterval(() => {
    if (document.visibilityState === 'hidden') return
    currentTime.value = Date.now()
    void loadPositions()
    void loadAlerts()
    void loadMonitor()
  }, 30000)
  await reloadPage()
  if (active && (positionError.value || plansError.value)) opStore.fail(opId, '部分交易计划数据读取失败')
  else opStore.complete(opId, '交易计划读取结束')
})

function deactivate() {
  active = false
  invalidateReads()
  stopPriceTimer()
}
onDeactivated(deactivate)
onUnmounted(() => {
  unwatch()
  deactivate()
})
</script>

<template>
  <div class="plans-page">
    <PlanReviewHistory class="history-row" />
    <div class="panel-left">
      <div class="panel-title">持仓列表</div>
      <p v-if="positionError" class="empty-sm" role="alert">{{ positionError }}</p>
      <div v-if="loadingPositions" class="loading-sm">加载中...</div>
      <div v-else-if="!positions.length" class="empty-sm">暂无持仓</div>
      <div v-else class="position-list">
        <div v-for="p in positions" :key="p.stock_code"
          class="position-item"
          :class="{ active: p.stock_code === selectedCode }"
          @click="selectedCode = p.stock_code">
          <div class="pos-main">
            <span class="pos-name">{{ p.stock_name }}</span>
            <span class="pos-code">{{ p.stock_code }}</span>
          </div>
          <div class="pos-sub">
            <span>现价 {{ fmtPrice(p.last_price) }}</span>
            <span :style="{ color: p.profit_ratio >= 0 ? '#e74c3c' : '#27ae60' }">
              {{ p.profit_ratio >= 0 ? '+' : '' }}{{ p.profit_ratio }}%
            </span>
          </div>
        </div>
      </div>
    </div>

    <div class="panel-right">
      <p v-if="legacyCodes.length" role="status" class="empty-sm">
        旧计划需重新确认后启用自动提醒：{{ legacyCodes.join('、') }}
      </p>
      <p v-if="monitorNotice" class="empty-sm">盘中监控：{{ monitorNotice }}</p>
      <!-- 今日告警（29-SPEC：止盈/止损/加仓触发记录，弹窗补弹的持久化入口） -->
      <p v-if="alertsError" class="empty-sm" role="alert">{{ alertsError }}</p>
      <p v-if="plansError" class="empty-sm" role="alert">{{ plansError }}</p>
      <div v-if="alerts.length" class="card alerts-card">
        <div class="card-head">
          <span class="card-title">今日告警</span>
          <span class="alert-count">{{ alerts.length }} 条</span>
        </div>
        <div v-for="a in alerts" :key="a.alert_id" class="alert-row">
          <span class="alert-badge" :style="{ background: ALERT_TYPE_META[a.trigger_type]?.color || '#888' }">
            {{ ALERT_TYPE_META[a.trigger_type]?.label || a.trigger_type }}
          </span>
          <span class="alert-stock" @click="selectedCode = a.stock_code">{{ a.stock_code }}<template v-if="a.stock_name"> {{ a.stock_name }}</template></span>
          <span class="alert-cond">{{ a.trigger_text }}</span>
          <span class="alert-price">目标价 {{ a.trigger_price }} → 现价 {{ a.last_price }}</span>
          <span class="alert-action" v-if="a.plan_action">{{ a.plan_action }}</span>
          <span class="alert-time">{{ a.fired_at?.slice(11) }}</span>
          <span class="alert-status" :class="a.status">{{ a.status === 'acked' ? '已读' : '未读' }}</span>
        </div>
      </div>

      <template v-if="selectedCode">
        <!-- 持仓摘要 -->
        <div v-if="selectedPos" class="card">
          <div class="card-head">
            <span class="card-title">{{ selectedPos.stock_name }} ({{ selectedCode }})</span>
            <button class="btn-generate" @click="doGenerate"
                    :disabled="flowEligibility ? !flowEligibility.eligible : false"
                    :title="flowEligibility?.reasons?.join('；') || ''">生成交易计划</button>
          </div>
          <div class="pos-summary">
            <span>持仓 {{ selectedPos.volume }}股</span>
            <span>成本 {{ fmtPrice(selectedPos.avg_price) }}</span>
            <span>现价 {{ fmtPrice(selectedPos.last_price) }}</span>
            <span>市值 {{ fmtPrice(selectedPos.market_value) }}</span>
            <span :style="{ color: selectedPos.profit_ratio >= 0 ? '#e74c3c' : '#27ae60' }">
              盈亏 {{ selectedPos.profit_ratio }}%
            </span>
          </div>
        </div>

        <!-- 交易计划卡片 -->
        <template v-if="currentPlan">
          <div class="card">
            <div class="card-head">
              <span class="card-title">操作建议</span>
              <span class="head-right">
                <span class="status-badge" :class="currentPlan.status">
                  {{ STATUS_META[currentPlan.status]?.label || currentPlan.status }}
                </span>
                <span class="plan-date">生成于 {{ currentPlan.plan_date }}</span>
                <span v-if="currentPlan.expires_at" class="plan-date">
                  {{ currentPlan.status === 'expired' ? '过期于' : '有效至' }}
                  {{ currentPlan.expires_at.slice(0, 16) }}
                </span>
              </span>
            </div>
            <div class="op-line">
              <span class="action-badge"
                :style="{ background: ACTION_META[currentPlan.action]?.color || '#999' }">
                {{ ACTION_META[currentPlan.action]?.label || currentPlan.action }}
              </span>
              <span class="conf">置信度 {{ currentPlan.confidence }}%</span>
              <span v-if="currentPlan.market_env_label" class="env-tag">
                大盘：{{ currentPlan.market_env_label }}
              </span>
            </div>
            <div class="detail-line"><b>理由：</b>{{ currentPlan.reason }}</div>
            <div v-if="currentPlan.risk" class="detail-line"><b>风险：</b>{{ currentPlan.risk }}</div>
            <PlanReviewLine v-if="currentPlan.status === 'active'" :review="currentReview" />
            <div v-if="currentPlan.status === 'active'" class="op-actions">
              <button type="button" class="btn-exec" :disabled="savingStatus || !canClosePlan" @click="changePlanStatus('executed')">标记已执行</button>
              <button type="button" class="btn-cancel" :disabled="savingStatus || !canClosePlan" @click="changePlanStatus('cancelled')">作废计划</button>
            </div>
          </div>

          <!-- 计划明细 -->
          <div v-if="planDetail" class="card">
            <div class="card-head">
              <span class="card-title">计划明细</span>
              <span v-if="realtimePrice" class="realtime-price">
                现价 <b>{{ fmtPrice(realtimePrice) }}</b>
              </span>
            </div>
            <div v-if="planDetail.target_weight" class="detail-line">
              <b>目标仓位：</b>{{ planDetail.target_weight }}
            </div>
            <div v-for="group in groups" v-show="planDetail[group.key]?.length" :key="group.key" class="plan-block">
              <div class="block-title" :class="group.color">{{ group.label }}</div>
              <div v-for="(item, i) in planDetail[group.key]" :key="item.condition_id || i" class="plan-item">
                <span class="plan-text">
                  <template v-if="planDetail.conditions_version === 1">
                    {{ item.kind === 'price_threshold' ? '自动价格提醒' : '人工核查' }} ·
                  </template>
                  {{ item.type ? item.type + '：' : '' }}{{ item.condition }}
                  <template v-if="item.action"> → {{ item.action }}</template>
                </span>
                <span v-if="currentPlan.status === 'active' && extractTargetPrice(item) && realtimePrice" class="price-distance"
                  :style="{ color: calcDistance(realtimePrice, extractTargetPrice(item)).color }">
                  {{ calcDistance(realtimePrice, extractTargetPrice(item)).label }}
                  <span class="dist-price">({{ item.price }}元)</span>
                </span>
              </div>
            </div>
          </div>

          <!-- K线图（标注止盈/止损/加仓价格） -->
          <div class="card" v-if="planDetail && currentPlan.status === 'active'">
            <div class="card-head">
              <span class="card-title">K线图</span>
              <div v-if="planDetail.conditions_version === 1" class="kline-legend">
                <span>参考线为实际报价阈值；K 线为前复权，不能据此判定触及。</span>
                <template v-for="group in groups" :key="group.key">
                  <span v-for="item in (planDetail[group.key] || []).filter(item => extractTargetPrice(item))"
                        :key="item.condition_id" class="legend-item" :class="group.color">
                    <span class="legend-dot" :class="group.color"></span>{{ group.label }} {{ item.price }}
                  </span>
                </template>
              </div>
            </div>
            <!-- klineRefreshKey变化时强制重新创建K线图组件 -->
            <PlansKlineChart
              :key="klineRefreshKey"
              :code="selectedCode"
              :plan-detail="planDetail" />
          </div>
        </template>

        <div v-else class="empty-sm">暂无交易计划，点击「生成交易计划」开始。</div>

        <div v-if="errMsg" class="status-bar" :class="{ error: errMsg.includes('失败') }">
          {{ errMsg }}
        </div>
      </template>
      <div v-else class="empty-sm">请从左侧选择一只持仓股票</div>
    </div>
  </div>
</template>

<style scoped>
.plans-page { display: grid; grid-template-columns: 280px minmax(0, 1fr); grid-template-rows: auto minmax(0, 1fr); gap: 12px; padding: 8px; height: calc(100vh - 60px); }
.history-row { grid-column: 1 / -1; }
.panel-left { width: 280px; flex-shrink: 0; overflow-y: auto; }
.panel-right { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; }
@media (max-width: 720px) {
  .plans-page { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto auto minmax(0, 1fr); }
  .panel-left { width: 100%; max-height: 35vh; }
}

.panel-title { font-size: 15px; font-weight: 600; color: #333; padding: 8px 12px; }
.loading-sm, .empty-sm { text-align: center; padding: 24px; color: #999; font-size: 13px; }

.position-list { display: flex; flex-direction: column; gap: 2px; margin: 0 8px; }
.position-item { padding: 10px 12px; border-radius: 6px; cursor: pointer; transition: background 0.15s; font-size: 13px; }
.position-item:hover { background: #f5f6fa; }
.position-item.active { background: #eaf2fb; border-left: 3px solid #2980b9; }
.pos-main { display: flex; justify-content: space-between; margin-bottom: 2px; }
.pos-name { font-weight: 500; color: #333; }
.pos-code { color: #999; font-size: 12px; }
.pos-sub { display: flex; gap: 8px; color: #666; font-size: 12px; }

.card { background: #fff; border: 1px solid #eee; border-radius: 8px; padding: 14px; margin-bottom: 10px; }
.alerts-card { border-left: 3px solid #2980b9; }
.alert-count { font-size: 12px; color: #999; }
.alert-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 8px 0; font-size: 13px; color: #666; border-bottom: 1px solid #f0f0f0; }
.alert-row:last-child { border-bottom: none; }
.alert-badge { padding: 2px 8px; border-radius: 3px; color: #fff; font-size: 11px; font-weight: 600; flex-shrink: 0; }
.alert-stock { color: #2980b9; cursor: pointer; font-weight: 600; }
.alert-cond { flex: 1 1 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.alert-price { font-size: 12px; color: #666; }
.alert-action { color: #333; font-weight: 500; }
.alert-time { font-size: 11px; color: #999; }
.alert-status { font-size: 11px; padding: 1px 6px; border-radius: 3px; }
.alert-status.acked { background: #f0f0f0; color: #999; }
.alert-status.fired { background: #e74c3c33; color: #e74c3c; font-weight: 600; }
.card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
.card-title { font-size: 15px; font-weight: 600; color: #333; }
.plan-date { font-size: 12px; color: #999; }
.head-right { display: flex; align-items: center; gap: 8px; }
.status-badge { font-size: 12px; padding: 2px 8px; border-radius: 3px; }
.status-badge.active { color: #27ae60; background: #eafaf1; }
.status-badge.executed, .status-badge.cancelled, .status-badge.expired { color: #7f8c8d; background: #f0f0f0; }
.op-actions { display: flex; gap: 8px; margin-top: 10px; }
.btn-exec { padding: 6px 14px; border: none; border-radius: 5px; background: #27ae60; color: #fff; cursor: pointer; font-size: 13px; }
.btn-cancel { padding: 6px 14px; border: 1px solid #ccc; border-radius: 5px; background: #fff; color: #666; cursor: pointer; font-size: 13px; }

.pos-summary { display: flex; flex-wrap: wrap; gap: 14px; font-size: 13px; color: #666; }
.btn-generate { padding: 7px 16px; border: none; border-radius: 5px; background: #2980b9; color: #fff; cursor: pointer; font-size: 13px; }
.btn-generate:disabled { opacity: .5; cursor: not-allowed; }

.op-line { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.action-badge { padding: 3px 12px; border-radius: 4px; color: #fff; font-size: 13px; font-weight: 600; }
.conf { font-size: 13px; color: #555; }
.env-tag { font-size: 12px; color: #666; background: #f0f0f0; padding: 2px 8px; border-radius: 3px; }
.detail-line { font-size: 13px; color: #555; line-height: 1.5; margin-bottom: 4px; word-break: break-word; }

.plan-block { margin-top: 8px; }
.block-title { font-size: 13px; font-weight: 600; margin-bottom: 4px; }
.block-title.green { color: #27ae60; }
.block-title.red { color: #e74c3c; }
.plan-item { font-size: 13px; color: #555; padding: 3px 0; display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.plan-text { flex: 1; min-width: 200px; }
.price-distance { font-size: 12px; font-weight: 600; white-space: nowrap; flex-shrink: 0; }
.dist-price { font-weight: 400; opacity: 0.7; }
.realtime-price { font-size: 12px; color: #2980b9; }

.kline-legend { display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; }
.legend-item { display: flex; align-items: center; gap: 4px; color: #555; }
.legend-dot { width: 10px; height: 3px; border-radius: 1px; display: inline-block; }
.legend-dot.green { background: #27ae60; }
.legend-dot.red { background: #e74c3c; }
.legend-dot.orange { background: #f39c12; }

.status-bar { padding: 8px 12px; background: #eaf2fb; color: #2980b9; border-radius: 4px; font-size: 13px; }
.status-bar.error { background: #fdf0ed; color: #e74c3c; }
</style>
