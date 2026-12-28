<script setup lang="ts">
defineOptions({ name: 'SimPage' })
/**
 * 分钟级实时模拟盘页（spec 64）
 *
 * 五区块：账户概览 / 挂载清单 / 持仓 / 成交流水 / 净值。
 * 挂载支持两种：独立（一策略一仓）、组合（多策略共管一仓，按 or/and 合并）。
 * 盘中后端每 60s 自动跑策略撮合，成交经 WS `sim_trade` 实时刷新本页。
 */
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useSimStore } from '@/stores/sim'
import { getStrategyList } from '@/api/strategies'
import type { StrategyMeta } from '@/api/strategies'
import { searchStocks } from '@/api/market'
import { triggerSimTick } from '@/api/sim'
import type { SimCondition, SimRoute } from '@/types'
import ConditionOrders from './sim/ConditionOrders.vue'
import TradesChart from './sim/TradesChart.vue'

const store = useSimStore()
const strategies = ref<StrategyMeta[]>([])
const mode = ref<'single' | 'combo'>('single')
const newCode = ref('')
const newStrategy = ref('')
const comboKeys = ref<string[]>([])
const combine = ref<'or' | 'and'>('or')
const addErr = ref('')
const strategyError = ref('')
const routeError = ref('')
const adding = ref(false)
const ticking = ref(false)
const updating = ref(false)
const initializing = ref(true)
const busy = computed(() => initializing.value || store.loading || adding.value || ticking.value || updating.value || store.replaying)
const tickMsg = ref('')
const tickFrame = ref<'1m' | '1d'>('1m')
const tickIssues = ref<string[]>([])
const skipReason: Record<string, string> = {
  replaying: '正在回放', non_trading_day: '非交易日', calendar_unverified: '交易日历未核实',
  outside_hours: '当前不在交易时段', not_daily_phase: '当前不在日线执行时段', no_routes: '没有可执行的挂载项',
}
const recoCode = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let refreshing = false
let disposed = false

/** 挂载起始日（默认空=不回放）；设了则添加后后端从该日起历史重演（清账本） */
const startDate = ref('')
const riskPriority = ref(5)
const riskMaxPct = ref(15)
const riskStopPct = ref(8)

/** 股票代码联想（与顶栏搜索同源 `/market/search`）；选中即回填代码，不跳转 */
const suggestions = ref<Array<{ code: string; name: string }>>([])
const showDropdown = ref(false)
let suggestTimer: ReturnType<typeof setTimeout> | null = null
let suggestVersion = 0
const suggestError = ref('')

function loadSuggestions() {
  const version = ++suggestVersion
  if (suggestTimer) clearTimeout(suggestTimer)
  suggestError.value = ''
  suggestions.value = []
  showDropdown.value = false
  const val = newCode.value.trim()
  if (!val) return
  suggestTimer = setTimeout(async () => {
    try {
      const r = await searchStocks(val, 10)
      if (version !== suggestVersion) return
      if (r.code !== 200) throw new Error(r.msg || '未能查询股票')
      suggestions.value = r.data
      showDropdown.value = r.data.length > 0
    } catch (e: any) {
      if (version === suggestVersion) suggestError.value = `股票联想失败：${e.message}`
    }
  }, 200)
}

function pickStock(item: { code: string; name: string }) {
  onCodeBlur()
  newCode.value = item.code
  suggestions.value = []
  showDropdown.value = false
}

function onCodeBlur() {
  ++suggestVersion
  if (suggestTimer) clearTimeout(suggestTimer)
  showDropdown.value = false
}

/** 历史重演会清空模拟盘全部成交/持仓/净值，操作前必须显式确认 */
const REPLAY_CONFIRM = '历史重演将清空模拟盘全部成交、持仓与净值，且不可恢复。确定继续？'

/** 按周期取挂载项内的策略（策略列按 日线/分时 拆列纵向展示；引用缺 timeframe 时回退挂载项周期） */
function strategiesByTf(r: SimRoute, tf: '1d' | '1m') {
  return r.strategies.filter(s => (s.timeframe || r.timeframe) === tf)
}

/** 组合徽标（or/and）显示在第一个非空的策略列；独立项不显示 */
function badgeTf(r: SimRoute): '1d' | '1m' | '' {
  if (r.mode !== 'combo') return ''
  return strategiesByTf(r, '1d').length ? '1d' : '1m'
}

/** 可挂载策略按周期分为「日线策略 / 分时策略」（仅 1d/1m，与后端一致） */
const strategyGroups = computed(() =>
  [{ key: '1d', label: '日线策略' }, { key: '1m', label: '分时策略' }]
    .map(g => ({ ...g, items: strategies.value.filter(s => s.timeframe === g.key) }))
    .filter(g => g.items.length > 0))

/** 成交图可选股票：成交流水 ∪ 持仓 ∪ 挂载清单（去重，名称缺失时回退代码） */
const chartCodes = computed(() => {
  const m = new Map<string, string>()
  const put = (code: string, name: string) => {
    if (code && !m.has(code)) m.set(code, name || code)
  }
  for (const t of store.trades) put(t.stock_code, t.stock_name)
  for (const p of store.positions) put(p.stock_code, p.stock_name)
  for (const r of store.routes) put(r.stock_code, r.stock_name)
  return [...m].map(([code, label]) => ({ code, label }))
})

/** 页面可见时跟踪后台回放和挂载，避免旧页面的请求使新页面停在忙碌状态。 */
function schedulePoll(immediately = false) {
  clearTimeout(timer)
  if (disposed || initializing.value || refreshing || document.visibilityState === 'hidden') return
  timer = setTimeout(refreshActivePage, immediately ? 0 : store.replaying ? 1500 : 15000)
}

async function refreshActivePage() {
  if (disposed || refreshing || document.visibilityState === 'hidden') return
  if (busy.value && !store.replaying) {
    schedulePoll()
    return
  }
  refreshing = true
  try {
    const refreshed = await store.pollReplay()
    if (disposed || busy.value) return
    if (!refreshed) await store.loadLight(true)
    if (!disposed && !busy.value) await store.loadConditions()
  } finally {
    refreshing = false
    schedulePoll()
  }
}

function onVisibilityChange() {
  schedulePoll(true)
}

watch(() => store.replaying, () => schedulePoll())

onMounted(async () => {
  void loadStrategies()
  // 快速离开时无需启动回放查询和轮询。
  await Promise.resolve()
  if (disposed) return
  const refreshed = await store.pollReplay()
  if (disposed) return
  if (!store.replaying) {
    if (!refreshed) await store.load()
    if (disposed) return
    await store.loadConditions()
  }
  if (disposed) return
  store.initRealtime()
  initializing.value = false
  document.addEventListener('visibilitychange', onVisibilityChange)
  schedulePoll()
})
onUnmounted(() => {
  disposed = true
  onCodeBlur()
  store.stopRealtime()
  clearTimeout(timer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})

async function loadStrategies() {
  strategyError.value = ''
  try {
    const r = await getStrategyList()
    if (r.code !== 200) throw new Error(r.msg || '查询失败')
    strategies.value = r.data
  } catch (e: any) {
    strategyError.value = `策略列表加载失败：${e.message}`
  }
}

async function onAdd() {
  if (busy.value) return
  addErr.value = ''
  if (!newCode.value.trim()) {
    addErr.value = '请填写股票代码'
    return
  }
  if (!Number.isInteger(riskPriority.value) || riskPriority.value < 0 || riskMaxPct.value <= 0 || riskMaxPct.value > 100
      || riskStopPct.value <= 0 || riskStopPct.value > 100) {
    addErr.value = '风控参数无效。优先级须为非负整数，单股上限与止损须大于 0% 且不超过 100%。'
    return
  }
  if (mode.value === 'single' && !newStrategy.value) { addErr.value = '请选择策略'; return }
  if (mode.value === 'combo' && comboKeys.value.length === 0) { addErr.value = '请至少选择一个策略'; return }
  if (startDate.value && !window.confirm(REPLAY_CONFIRM)) return
  adding.value = true
  const risk = {
    priority: riskPriority.value,
    max_position_pct: riskMaxPct.value / 100,
    stop_loss_pct: riskStopPct.value / 100,
  }
  try {
    if (mode.value === 'single') {
      await store.addSingle(newCode.value.trim(), newStrategy.value, startDate.value, risk)
    } else {
      await store.addCombo(newCode.value.trim(), comboKeys.value, combine.value, startDate.value, risk)
    }
    newCode.value = ''
    newStrategy.value = ''
    comboKeys.value = []
    startDate.value = ''
    if (!store.replaying && !disposed) void store.loadConditions()
  } catch (e: any) {
    addErr.value = e.response?.data?.msg || e.message || '添加失败'
  } finally {
    adding.value = false
  }
}

/** 手动重新回放（用各挂载项自带起始日）；清空账本，需确认 */
async function onReplay() {
  if (busy.value || !window.confirm(REPLAY_CONFIRM)) return
  await store.replay()
  if (!disposed) void store.loadConditions()
}

async function onTick() {
  if (busy.value) return
  ticking.value = true
  tickIssues.value = []
  tickMsg.value = '触发中…'
  try {
    const frame = tickFrame.value
    const r = await triggerSimTick(frame)
    if (r.code !== 200) throw new Error(r.error || r.msg || r.message || '触发失败')
    const { skipped, errors, condition_errors = [], executed } = r.data
    tickIssues.value = [...errors, ...condition_errors].map(issue =>
      [issue.stock_code, issue.condition_id ? `条件单 ${issue.condition_id}` : '', issue.error].filter(Boolean).join(' ')
    ).filter(Boolean)
    if (skipped) {
      tickMsg.value = `${skipReason[skipped] || skipped}，本轮未执行`
      return
    }
    tickMsg.value = `已检查${frame === '1d' ? '日线策略' : '分时策略和条件单'}，成交 ${executed.length} 笔`
      + (errors.length ? `，有 ${errors.length} 项异常` : '')
    if (condition_errors.length) tickMsg.value += `，条件单异常 ${condition_errors.length} 项`
    if (!disposed) await store.load()
    if (!disposed) await store.loadConditions()
  } catch (e: any) {
    tickMsg.value = e.response?.data?.error || e.response?.data?.msg || e.message || '触发失败'
  } finally {
    ticking.value = false
  }
}

/** AI 策略推荐（对该股判别适合的内置策略，spec 67） */
async function onRecommend() {
  if (store.recoLoading) return
  const code = recoCode.value.trim()
  if (!code) return
  await store.recommend(code)
}

/** 条件清单展开（每次只展开一个挂载项，spec 68） */
const expandedId = ref<number | null>(null)
function toggleConditions(id: number) {
  expandedId.value = expandedId.value === id ? null : id
}
function conditionsFor(route: SimRoute) {
  return store.conditions.find(c => c.stock_code === route.stock_code && c.position_key === route.position_key)
}

function onToggle(route: SimRoute, event: Event) {
  const checkbox = event.target as HTMLInputElement
  const enabled = checkbox.checked
  checkbox.checked = route.enabled
  void changeRoute(route, enabled)
}

async function changeRoute(route: SimRoute, enabled?: boolean) {
  if (busy.value) return
  const label = `${route.stock_name} ${route.stock_code} 的${route.strategies.map(s => s.name).join('、')}`
  if (enabled == null && !window.confirm(`确认删除挂载「${label}」？`)) return
  routeError.value = ''
  updating.value = true
  try {
    if (enabled == null) await store.remove(route)
    else await store.toggle(route, enabled)
    if (!disposed) void store.loadConditions()
  } catch (e: any) {
    routeError.value = e.response?.data?.msg || e.message || '挂载更新失败'
  } finally {
    updating.value = false
  }
}

/** 条件按类别分组：买入 / 卖出 / 其他（前置、持仓等） */
const COND_GROUP_LABELS: Record<string, string> = {
  buy: '买入条件', sell: '卖出条件', other: '其他条件（前置/持仓）',
}
const COND_GROUP_ORDER = ['buy', 'sell', 'other']
function quoteTime(stamp?: string | null): string {
  const match = /^(\d{4})(\d{2})(\d{2})(?:(\d{2})(\d{2})(\d{2}))?$/.exec(stamp || '')
  if (!match) return ''
  const [, year, month, day, hour, minute, second] = match
  const date = `${year}-${month}-${day}`
  const time = hour ? `${hour}:${minute}:${second}` : '00:00:00'
  const iso = `${date}T${time}.000Z`
  const value = new Date(iso)
  if (!Number.isFinite(value.getTime()) || value.toISOString() !== iso) return ''
  return hour ? `${date} ${time}` : date
}

function conditionGroups(conditions: SimCondition[]) {
  const by: Record<string, SimCondition[]> = { buy: [], sell: [], other: [] }
  for (const c of conditions) (by[c.side] ||= []).push(c)
  return COND_GROUP_ORDER.filter(k => by[k].length)
    .map(k => ({ key: k, label: COND_GROUP_LABELS[k], items: by[k] }))
}

function fmt(n: number | undefined, d = 2) {
  return typeof n === 'number' && Number.isFinite(n) ? n.toFixed(d) : '—'
}
const ratio = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 4 })
function riskPercent(n?: number) {
  return typeof n === 'number' && Number.isFinite(n) ? ratio.format(n) : '—'
}
function pnlClass(n: number) {
  return n > 0 ? 'up' : (n < 0 ? 'down' : '')
}
function sideText(s: string) {
  return s === 'buy' ? '买' : '卖'
}

/** 不同股票可挂载同一策略，行内操作以挂载 ID 区分。 */
const editingId = ref<number | null>(null)
const editStrategy = ref('')
const editComboKeys = ref<string[]>([])
const editCombine = ref<'or' | 'and'>('or')
const editErr = ref('')

function startEdit(r: SimRoute) {
  editingId.value = r.id
  editErr.value = ''
  if (r.mode === 'combo') {
    editComboKeys.value = r.strategies.map(s => s.key)
    editCombine.value = r.combine || 'or'
  } else {
    editStrategy.value = r.strategies[0]?.key || ''
  }
}
function cancelEdit() {
  editingId.value = null
  editErr.value = ''
}
async function saveEdit(r: SimRoute) {
  if (busy.value) return
  editErr.value = ''
  if (r.mode === 'combo') {
    if (editComboKeys.value.length === 0) { editErr.value = '请至少选择一个策略'; return }
  } else if (!editStrategy.value) {
    editErr.value = '请选择策略'
    return
  }
  updating.value = true
  try {
    if (r.mode === 'combo') {
      await store.updateStrategy(r, { strategies: editComboKeys.value, combine: editCombine.value })
    } else {
      await store.updateStrategy(r, { strategyKey: editStrategy.value })
    }
    editingId.value = null
    if (!disposed) void store.loadConditions()
    if (r.start_date) tickMsg.value = '策略已更新，历史回放结果已过期；如需按新策略重放，请点「重新回放」'
  } catch (e: any) {
    editErr.value = e.response?.data?.msg || e.message || '保存失败'
  } finally {
    updating.value = false
  }
}
</script>

<template>
  <div class="sim-page">
    <!-- 账户概览 -->
    <section class="card">
      <div class="card-head">
        <h2>模拟账户</h2>
        <div class="head-actions">
          <button class="btn" @click="onReplay" :disabled="busy || !store.routes.some(r => r.enabled)">
            {{ store.replaying ? '回放中…' : '重新回放' }}
          </button>
          <select v-model="tickFrame" class="btn tick-frame" aria-label="触发周期" :disabled="busy">
            <option value="1m">分时与条件单</option>
            <option value="1d">日线策略</option>
          </select>
          <button class="btn" @click="onTick" :disabled="busy">手动触发</button>
        </div>
      </div>
      <p v-if="store.replayMsg" class="tick-msg" role="status">{{ store.replayMsg }}</p>
      <p v-if="store.replaying" class="tick-msg">回放结束后会统一更新账户、持仓、成交与净值。</p>
      <p v-if="tickMsg" class="tick-msg" role="status">{{ tickMsg }}</p>
      <ul v-if="tickIssues.length" class="tick-issues err" role="alert">
        <li v-for="(issue, index) in tickIssues" :key="index">{{ issue }}</li>
      </ul>
      <p v-if="store.error" class="err" role="alert">
        模拟盘数据未更新。{{ store.error }}
        <button class="link" :disabled="busy" @click="store.load()">重试</button>
      </p>
      <p v-if="store.navSaveError" class="err" role="alert">
        {{ store.navSaveError.trade_date }} 的净值未保存，已成交的记录仍有效。
        <template v-if="store.navSaveError.pending_prices">持仓市值和盈亏含临时估值，重启后可能变化。</template>
        净值表仅显示已保存的记录。
      </p>
      <div v-if="store.account" class="metrics">
        <div class="metric"><span class="label">持仓市值</span><span class="value">{{ fmt(store.account.market_value) }}</span></div>
        <div class="metric"><span class="label">持仓成本</span><span class="value">{{ fmt(store.account.cost) }}</span></div>
        <div class="metric"><span class="label">浮动盈亏</span><span class="value" :class="pnlClass(store.account.unrealized_pnl)">{{ fmt(store.account.unrealized_pnl) }}</span></div>
        <div class="metric"><span class="label">已实现盈亏</span><span class="value" :class="pnlClass(store.account.realized_pnl)">{{ fmt(store.account.realized_pnl) }}</span></div>
        <div class="metric"><span class="label">总盈亏</span><span class="value" :class="pnlClass(store.account.total_pnl)">{{ fmt(store.account.total_pnl) }}</span></div>
        <div class="metric"><span class="label">持仓数</span><span class="value">{{ store.account.position_count }}</span></div>
      </div>
      <p v-else-if="initializing || store.loading" class="empty" role="status">正在读取模拟账户…</p>
    </section>

    <!-- 挂载清单 -->
    <section class="card">
      <h3>挂载清单</h3>
      <p v-if="strategyError" class="err" role="alert">{{ strategyError }} <button class="link" @click="loadStrategies">重试</button></p>
      <p v-if="routeError" class="err" role="alert">{{ routeError }}</p>

      <!-- 选股框置于清单上方：先选后看，符合「添加 → 表格出现新行」的阅读顺序 -->
      <fieldset class="add-row route-form" :disabled="busy" aria-label="添加挂载">
        <div class="mode-tabs">
          <button :class="{ active: mode === 'single' }" :aria-pressed="mode === 'single'" @click="mode = 'single'">独立</button>
          <button :class="{ active: mode === 'combo' }" :aria-pressed="mode === 'combo'" @click="mode = 'combo'">组合</button>
        </div>
        <div class="code-search">
          <label>股票代码
            <input v-model="newCode" placeholder="股票代码 如 600519" @keyup.enter="onAdd"
                   @input="loadSuggestions" @focus="loadSuggestions" @blur="onCodeBlur" />
          </label>
          <ul v-if="showDropdown" class="suggest-dropdown">
            <li v-for="item in suggestions" :key="item.code" @mousedown.prevent="pickStock(item)">
              <span class="sd-code">{{ item.code }}</span>
              <span class="sd-name">{{ item.name }}</span>
            </li>
          </ul>
        </div>
        <label class="start-date">回放起始日（选填）
          <input type="date" v-model="startDate" class="date-input"
                 title="留空仅实时运行，设置后将从该日起历史重演，清空现有模拟盘账本" />
        </label>
        <label v-if="mode === 'single'" class="strategy-select">策略
          <select v-model="newStrategy">
            <option value="">选择策略</option>
            <optgroup v-for="g in strategyGroups" :key="g.key" :label="g.label">
              <option v-for="s in g.items" :key="s.key" :value="s.key">{{ s.name }}</option>
            </optgroup>
          </select>
        </label>
        <div v-else class="combine-options">
          <label class="radio"><input type="radio" value="or" v-model="combine" /> or</label>
          <label class="radio"><input type="radio" value="and" v-model="combine" /> and</label>
        </div>
        <label>优先级<input v-model.number="riskPriority" type="number" min="0" class="risk-input" title="数值越大越先处理" /></label>
        <label>单股上限 (%)<input v-model.number="riskMaxPct" type="number" min="0" max="100" step="any" class="risk-input" /></label>
        <label>止损 (%)<input v-model.number="riskStopPct" type="number" min="0" max="100" step="any" class="risk-input" /></label>
        <button class="btn primary" @click="onAdd">{{ adding ? '添加中…' : '添加' }}</button>
      </fieldset>
      <p v-if="startDate" class="warn hint" role="status">填写起始日会重算整个模拟账户，成功后将替换原有持仓、成交和净值。</p>
      <p v-if="addErr || suggestError" class="err" role="alert">{{ addErr || suggestError }}</p>
      <!-- 组合：多选策略（按日线/分时分组） -->
      <div v-if="mode === 'combo'" class="combo-picker">
        <div v-for="g in strategyGroups" :key="g.key" class="pick-group">
          <div class="pick-group-title">{{ g.label }}</div>
          <div class="pick-group-items">
            <label v-for="s in g.items" :key="s.key" class="pick">
              <input type="checkbox" :value="s.key" v-model="comboKeys" /> {{ s.name }}
            </label>
          </div>
        </div>
      </div>

      <div v-if="store.routes.length" class="table-scroll">
      <table class="routes-table">
        <thead>
          <tr><th>股票</th><th>日线策略</th><th>分时策略</th><th>风控</th><th>起始日</th><th>启用</th><th>操作</th></tr>
        </thead>
        <tbody>
          <template v-for="r in store.routes" :key="r.id">
            <tr>
              <td class="stock-cell">
                <span v-if="r.stock_name && r.stock_name !== r.stock_code" class="stock-name">{{ r.stock_name }}</span>
                <span class="stock-code">{{ r.stock_code }}</span>
              </td>
              <td v-if="editingId === r.id" colspan="2" class="strat-cell">
                <div v-if="r.mode === 'combo'">
                  <div class="edit-combo">
                    <label class="radio"><input type="radio" value="or" v-model="editCombine" /> or</label>
                    <label class="radio"><input type="radio" value="and" v-model="editCombine" /> and</label>
                  </div>
                  <div class="edit-picker">
                    <div v-for="g in strategyGroups" :key="g.key" class="pick-group">
                      <div class="pick-group-title">{{ g.label }}</div>
                      <div class="pick-group-items">
                        <label v-for="s in g.items" :key="s.key" class="pick">
                          <input type="checkbox" :value="s.key" v-model="editComboKeys" /> {{ s.name }}
                        </label>
                      </div>
                    </div>
                  </div>
                </div>
                <select v-else v-model="editStrategy">
                  <option value="">选择策略</option>
                  <optgroup v-for="g in strategyGroups" :key="g.key" :label="g.label">
                    <option v-for="s in g.items" :key="s.key" :value="s.key">{{ s.name }}</option>
                  </optgroup>
                </select>
              </td>
              <template v-else>
                <td class="strat-cell">
                  <span v-if="badgeTf(r) === '1d'" class="badge combo-badge">{{ r.combine }}</span>
                  <div v-for="s in strategiesByTf(r, '1d')" :key="s.key" class="strat-line">{{ s.name }}</div>
                </td>
                <td class="strat-cell">
                  <span v-if="badgeTf(r) === '1m'" class="badge combo-badge">{{ r.combine }}</span>
                  <div v-for="s in strategiesByTf(r, '1m')" :key="s.key" class="strat-line">{{ s.name }}</div>
                </td>
              </template>
              <td class="risk-cell">
                <span>优先级 {{ r.priority ?? '—' }}</span>
                <span>上限 {{ riskPercent(r.max_position_pct) }} · 止损 {{ riskPercent(r.stop_loss_pct) }}</span>
              </td>
              <td class="dim">{{ r.start_date || '—' }}</td>
              <td>
                <input type="checkbox" :checked="r.enabled" :disabled="busy" :aria-label="`启用 ${r.stock_code} 挂载`"
                       @change="onToggle(r, $event)" />
              </td>
              <td class="ops">
                <span v-if="editingId === r.id">
                  <button class="link" :disabled="busy" @click="saveEdit(r)">保存</button>
                  <button class="link danger" @click="cancelEdit">取消</button>
                </span>
                <span v-else>
                  <button class="link" :disabled="busy" @click="startEdit(r)">编辑</button>
                  <button class="link" :aria-expanded="expandedId === r.id" @click="toggleConditions(r.id)">条件</button>
                  <button class="link danger" :disabled="busy" @click="changeRoute(r)">删除</button>
                </span>
                <span v-if="editingId === r.id && editErr" class="err">{{ editErr }}</span>
              </td>
            </tr>
            <tr v-if="expandedId === r.id" class="cond-row">
              <td colspan="7">
                <div v-for="s in (conditionsFor(r)?.strategies || [])"
                     :key="s.strategy_key" class="cond-group">
                  <div class="cond-title">
                    {{ s.name }}
                    <template v-if="quoteTime(s.as_of)">
                      <span class="cond-time">{{ s.realtime_preview ? '盘中预览' : '截至' }} {{ quoteTime(s.as_of) }}</span>
                      <span v-if="!s.error && s.buy_ready" class="ready ready-buy">买入条件满足</span>
                      <span v-if="!s.error && s.sell_ready" class="ready ready-sell">卖出条件满足</span>
                    </template>
                    <span v-else class="cond-time">行情时间未核实</span>
                  </div>
                  <p v-if="s.error" class="err">{{ s.error }}</p>
                  <div v-else class="cond-groups">
                    <div v-for="g in conditionGroups(s.conditions)" :key="g.key"
                         class="cond-group-block">
                      <div class="cond-group-title" :class="g.key">{{ g.label }}</div>
                      <div v-for="(c, i) in g.items" :key="i" class="cond-item">
                        <span class="dot" :class="{ on: c.satisfied }"></span>
                        <span class="c-label">{{ c.label }}</span>
                        <span class="c-detail">{{ c.detail }}</span>
                      </div>
                    </div>
                  </div>
                </div>
                <p v-if="store.conditionsError" class="err" role="alert">
                  {{ store.conditionsError }} <button class="link" @click="store.loadConditions()">重试</button>
                </p>
                <p v-else-if="!conditionsFor(r)?.strategies.length" class="empty">
                  {{ store.conditionsLoading ? '条件加载中…' : '此挂载暂无可用策略条件' }}
                </p>
                <!-- 77-SPEC：条件触发单（本地停止单）——挂载行内管理 -->
                <ConditionOrders :stock-code="r.stock_code" :mount-id="r.id" />
              </td>
            </tr>
          </template>
        </tbody>
      </table>
      </div>
      <p v-else-if="!busy && !store.error" class="empty">尚未挂载策略</p>
    </section>

    <!-- AI 策略推荐（spec 67） -->
    <section class="card">
      <h3>AI 策略推荐</h3>
      <p class="hint">输入股票代码，由 AI 结合该股技术特征从策略库判别适合的策略（仅供参考）</p>
      <div class="add-row">
        <input v-model="recoCode" :disabled="store.recoLoading" placeholder="股票代码（AI 判别）" @keyup.enter="onRecommend" />
        <button class="btn primary" :disabled="store.recoLoading" @click="onRecommend">
          {{ store.recoLoading ? '判别中…' : 'AI 推荐' }}
        </button>
      </div>
      <p v-if="store.recoError" class="err">{{ store.recoError }}</p>
      <template v-if="store.recoResult">
        <p v-if="store.recoResult.market_view" class="market-view">
          {{ store.recoResult.stock_code }}：{{ store.recoResult.market_view }}
        </p>
        <table v-if="store.recoResult.recommendations.length">
          <thead>
            <tr><th>策略</th><th>评分</th><th>理由</th></tr>
          </thead>
          <tbody>
            <tr v-for="rec in store.recoResult.recommendations" :key="rec.strategy_key">
              <td>{{ rec.name }}<span class="code">{{ rec.strategy_key }}</span></td>
              <td>{{ rec.score }}</td>
              <td class="reason-full">{{ rec.reason }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="empty">AI 未给出推荐（可能该股特征不明显）</p>
      </template>
    </section>

    <!-- 持仓 -->
    <section class="card">
      <h3>持仓</h3>
      <table v-if="store.positions.length">
        <thead>
          <tr><th>持仓键</th><th>股票</th><th>数量</th><th>可卖</th><th>均价</th><th>现价</th><th>盈亏</th></tr>
        </thead>
        <tbody>
          <tr v-for="p in store.positions" :key="p.strategy_key + p.stock_code">
            <td>{{ p.strategy_key }}</td>
            <td>{{ p.stock_name || p.stock_code }}</td>
            <td>{{ p.qty }}</td>
            <td :class="{ warn: p.can_use_qty < p.qty }">{{ p.can_use_qty }}</td>
            <td>{{ fmt(p.avg_price, 3) }}</td>
            <td>{{ fmt(p.last_price, 3) }}</td>
            <td :class="pnlClass(p.pnl)">{{ fmt(p.pnl) }}（{{ fmt(p.pnl_pct) }}%）</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!store.error && !busy" class="empty">无持仓</p>
    </section>

    <!-- 成交流水 -->
    <section class="card">
      <h3>成交流水</h3>
      <TradesChart :codes="chartCodes" :revision="store.chartVersion" />
      <table v-if="store.trades.length">
        <thead>
          <tr><th>成交日</th><th>股票</th><th>方向</th><th>价格</th><th>数量</th><th>手续费</th><th>理由</th></tr>
        </thead>
        <tbody>
          <tr v-for="(t, i) in store.trades" :key="i">
            <td class="dim" :title="`写入时间 ${t.traded_at}`">{{ t.trade_date }}</td>
            <td>{{ t.stock_name || t.stock_code }}</td>
            <td :class="t.side === 'buy' ? 'up' : 'down'">{{ sideText(t.side) }}</td>
            <td>{{ fmt(t.price, 3) }}</td>
            <td>{{ t.qty }}</td>
            <td class="dim">{{ fmt(t.fees) }}</td>
            <td class="reason">{{ t.reason }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!store.error && !busy" class="empty">暂无成交</p>
    </section>

    <!-- 净值 -->
    <section class="card">
      <h3>净值</h3>
      <table v-if="store.nav.length">
        <thead>
          <tr><th>日期</th><th>持仓市值</th><th>已实现</th><th>浮动</th><th>总盈亏</th></tr>
        </thead>
        <tbody>
          <tr v-for="n in store.nav" :key="n.trade_date">
            <td>{{ n.trade_date }}</td>
            <td>{{ fmt(n.market_value) }}</td>
            <td :class="pnlClass(n.realized_pnl)">{{ fmt(n.realized_pnl) }}</td>
            <td :class="pnlClass(n.unrealized_pnl)">{{ fmt(n.unrealized_pnl) }}</td>
            <td :class="pnlClass(n.total_asset)">{{ fmt(n.total_asset) }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!store.error && !busy" class="empty">暂无净值记录</p>
    </section>
  </div>
</template>

<style scoped>
.sim-page {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  container-type: inline-size;
  font-variant-numeric: tabular-nums;
}
.card {
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: var(--space-4);
  min-width: 0;
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
}
.card h2 { font-size: 16px; margin: 0; }
.card h3 { font-size: 14px; margin: 0 0 10px; color: #333; }
.head-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
.tick-frame { color: var(--color-text); }
.tick-msg { font-size: 13px; color: var(--color-text-secondary); margin: 8px 0 0; overflow-wrap: anywhere; }
.metrics {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 12px;
  margin-top: 12px;
}
.metric { display: flex; flex-direction: column; gap: 4px; }
.metric .label { font-size: 12px; color: var(--color-text-secondary); }
.metric .value { font-size: 16px; font-weight: 600; overflow-wrap: anywhere; }
.table-scroll { overflow-x: auto; }
.risk-cell span { display: block; white-space: nowrap; }
.risk-cell span + span { font-size: var(--text-sm); color: var(--color-text-secondary); }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #f0f0f0; }
th { color: var(--color-text-secondary); font-weight: 500; background: var(--color-surface-hover); }
.code { color: #aaa; font-size: 12px; margin-left: 6px; }
/* 挂载清单股票列：中文名与代码上下两行 */
.stock-cell { white-space: nowrap; }
.stock-cell .stock-name { display: block; }
.stock-cell .stock-code { display: block; color: var(--color-text-secondary); font-size: 12px; }
/* 挂载清单策略列：同日线/分时多策略纵向排列；给最小宽度，避免被逐字折行 */
.strat-cell { vertical-align: top; min-width: 108px; }
.strat-line { font-size: 13px; line-height: 1.5; }
.routes-table th { white-space: nowrap; }
.badge {
  display: inline-block; padding: 1px 6px; border-radius: 4px;
  background: #eef2ff; color: #4a63c9; font-size: 12px;
}
.combo-badge { background: #fdeee0; color: #c9772a; margin-right: 6px; }
.empty { color: var(--color-text-muted); font-size: 13px; padding: 8px 0; margin: 0; }
.err { color: var(--color-danger); font-size: 13px; overflow-wrap: anywhere; }
.dim { color: var(--color-text-secondary); white-space: nowrap; }
.reason { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.reason-full { color: #555; white-space: normal; }
.hint { font-size: 13px; color: var(--color-text-secondary); margin: 0 0 8px; }
.market-view { font-size: 13px; color: #333; margin: 10px 0 6px; }
.cond-row td { background: #fafafa; }
.cond-group { padding: 4px 0; }
.cond-title { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; font-size: 13px; font-weight: 600; color: var(--color-text); margin-bottom: 4px; }
.cond-time { font-size: 12px; font-weight: 400; font-variant-numeric: tabular-nums; color: var(--color-text-secondary); }
.tick-issues { padding-left: 18px; max-height: 9em; overflow-y: auto; overflow-wrap: anywhere; }
.ready { font-size: 12px; padding: 0 6px; border-radius: 4px; margin-left: 6px; font-weight: 400; }
.ready-buy { background: #fde8e8; color: #d33; }
.ready-sell { background: #e8f5e8; color: #2a8f2a; }
.cond-groups { display: flex; flex-direction: row; flex-wrap: wrap; gap: 10px 24px; }
.cond-group-block { flex: 1 1 0; min-width: 180px; display: flex; flex-direction: column; gap: 2px; }
.cond-group-title { font-size: 12px; font-weight: 600; color: #666; }
.cond-group-title.buy { color: #d33; }
.cond-group-title.sell { color: #2a8f2a; }
.cond-group-title.other { color: #888; }
.cond-item { display: flex; align-items: center; gap: 8px; font-size: 12px; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: #ccc; flex: none; }
.dot.on { background: #2a8f2a; }
.c-label { color: #333; }
.c-detail { color: #999; }
.up { color: var(--color-up); }
.down { color: var(--color-down); }
.warn { color: var(--color-warning); }
.add-row {
  display: flex; align-items: center; gap: 8px; margin-bottom: 12px; flex-wrap: wrap;
}
.add-row input, .add-row select {
  padding: 5px 8px; border: 1px solid #ddd; border-radius: 6px; font-size: 13px;
}
/* 股票代码联想：与顶栏搜索同源的代码+名称下拉 */
.code-search { position: relative; }
.suggest-dropdown {
  position: absolute; top: 100%; left: 0; margin: 4px 0 0; padding: 4px 0;
  list-style: none; background: #fff; border: 1px solid #e0e0e0; border-radius: 6px;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1); z-index: 1000;
  max-height: 300px; overflow-y: auto; min-width: 220px;
}
.suggest-dropdown li {
  display: flex; align-items: center; gap: 10px; padding: 6px 12px;
  cursor: pointer; font-size: 13px;
}
.suggest-dropdown li:hover { background: #e8f0fe; }
.suggest-dropdown .sd-code {
  font-family: Consolas, "SFMono-Regular", monospace; font-size: 12px;
  color: #1a73e8; flex-shrink: 0;
}
.suggest-dropdown .sd-name {
  color: #333; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.mode-tabs { display: flex; border: 1px solid #ddd; border-radius: 6px; overflow: hidden; }
.mode-tabs button {
  padding: 5px 12px; border: none; background: #fff; cursor: pointer; font-size: 13px;
}
.mode-tabs button.active { background: var(--color-primary-active); color: #fff; }
.radio { display: inline-flex; align-items: center; gap: 3px; font-size: 13px; }
.combo-picker {
  display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px;
  padding: 10px; background: #fafafa; border-radius: 6px;
}
.pick-group { display: flex; flex-direction: column; gap: 4px; }
.pick-group-title { font-size: 12px; font-weight: 600; color: #666; }
.pick-group-items { display: flex; flex-wrap: wrap; gap: 8px 16px; }
.pick { display: inline-flex; align-items: center; gap: 4px; font-size: 13px; }
.ops { white-space: nowrap; }
/* 操作列按钮组：链接式按钮零间距会挤成一团 */
.ops > span { display: inline-flex; align-items: center; gap: 10px; }
.edit-combo { display: flex; gap: 12px; margin-bottom: 6px; }
.edit-picker {
  display: flex; flex-direction: column; gap: 6px;
  padding: 8px; background: #fafafa; border-radius: 6px;
}
.edit-picker .pick { font-size: 12px; }
.btn {
  padding: 5px 12px; border: 1px solid #ddd; background: #fff;
  border-radius: 6px; cursor: pointer; font-size: 13px;
}
.btn.primary { background: var(--color-primary-active); color: #fff; border-color: var(--color-primary-active); }
.link { border: none; background: none; cursor: pointer; color: var(--color-primary-hover); font-size: 13px; }
.link.danger { color: var(--color-danger); }
.route-form {
  display: grid;
  grid-template-columns: max-content minmax(128px, 1fr) 150px minmax(134px, 1.3fr) 76px 96px 84px max-content;
  align-items: end;
  border: 0;
  min-width: 0;
  padding: 0;
  margin: 0 0 12px;
}
.route-form :is(.code-search, label, select, input) { min-width: 0; }
.route-form label:not(.radio) {
  display: grid;
  gap: 5px;
  font-size: var(--text-sm);
  color: var(--color-text-secondary);
}
.route-form input:not([type=radio]), .route-form select, .btn, .mode-tabs, .combine-options { min-height: 34px; }
.route-form input:not([type=radio]), .route-form select { width: 100%; color: var(--color-text); }
.combine-options { display: flex; gap: 12px; }
.add-row input::placeholder { color: var(--color-text-muted); }
.sim-page :is(button, input, select):focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.btn:disabled, .link:disabled { opacity: .55; cursor: not-allowed; }
.btn:not(:disabled):hover { background: var(--color-surface-hover); }
.btn.primary:not(:disabled):hover { background: var(--color-primary-hover); }
.link:hover { text-decoration: underline; }
@container (max-width: 930px) {
  .route-form { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .mode-tabs button { flex: 1; }
  .metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@container (max-width: 640px) {
  .route-form { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .card { padding: 12px; }
  .card:has(> table) { overflow-x: auto; }
  .card > table { min-width: 520px; }
}
@container (max-width: 390px) {
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mode-tabs button { padding-inline: 6px; }
  .route-form :is(.code-search, .start-date, .strategy-select, .mode-tabs) { grid-column: 1 / -1; }
}
</style>
