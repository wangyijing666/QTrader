<template>
  <div>
    <!-- ① 单行工具条：股票选择 + 现价摘要 + 参数抽屉入口 + 天数档位 + 运行（布局改版方案A：
         高频操作全部收敛在一行并 sticky 置顶，低频参数收进抽屉，回测图成为首屏主体） -->
    <div class="bt-toolbar">
      <template v-if="!btConfirmedStock">
        <div class="stock-input-wrap">
          <input ref="btInputRef" v-model="btStockInput" class="input stock-input" placeholder="输入股票代码" @input="onBtStockInput" @keydown="onBtInputKeydown" @focus="onBtInputFocus" @blur="onBtInputBlur" />
          <button class="btn-confirm" :disabled="!btStockInput.trim()" @click="confirmStock">确定</button>
          <ul v-if="btShowSuggestions && btSuggestions.length" class="suggest-dropdown">
            <li v-for="s in btSuggestions" :key="s.code" @mousedown.prevent="pickSuggestion(s)">
              <span class="sug-name">{{ s.name }}</span>
              <span class="sug-code">{{ s.code }}</span>
            </li>
          </ul>
        </div>
        <span class="bt-toolbar-hint">输入代码并确认后即可回测</span>
      </template>
      <template v-else>
        <!-- 已确认股票：气泡 + 现价涨跌（替代原整张股票信息卡，完整行情看详情页） -->
        <span class="stock-bubble">
          <span class="stock-bubble-name">{{ btConfirmedStock.name }}</span>
          <span class="stock-bubble-code">{{ btConfirmedStock.code }}</span>
          <span class="stock-bubble-remove" @click="clearStock">&times;</span>
        </span>
        <span v-if="btQuote" class="bt-quote-inline">
          <b :class="btQuote.change == null ? '' : btQuote.change >= 0 ? 'up' : 'down'">{{ btQuote.last_price.toFixed(2) }}</b>
          <span v-if="btQuote.change != null && btQuote.change_pct != null"
                :class="btQuote.change >= 0 ? 'up' : 'down'">{{ btQuote.change >= 0 ? '+' : '' }}{{ btQuote.change.toFixed(2) }} ({{ btQuote.change_pct >= 0 ? '+' : '' }}{{ btQuote.change_pct.toFixed(2) }}%)</span>
        </span>

        <span class="bt-toolbar-sep"></span>
        <!-- 参数摘要 chip：可见不占地，点开抽屉编辑 -->
        <button class="bt-params-chip" title="回测参数设置" @click="btDrawerOpen = true">⚙ {{ paramsSummary }}</button>
        <!-- 天数快捷档位：点选即设；已有结果时立即重跑 -->
        <div class="bt-day-chips">
          <button v-for="d in dayChips" :key="d.v" class="bt-day-chip" :class="{ on: btDays === d.v }" @click="pickDays(d.v)">{{ d.label }}</button>
        </div>
        <button class="btn-primary bt-run-btn" :disabled="btLoading" @click="doBacktest">{{ btLoading ? '回测中...' : '▶ 开始回测' }}</button>
      </template>
    </div>

    <!-- ② 回测成绩单上移到图表上方：回测完成第一眼看到指标，再看图对账 -->
    <div v-if="btResult && strategyKey !== 'nine-turn'" class="metrics-row">
      <div class="metric-card" :class="(displayMetrics?.total_return_pct ?? 0) >= 0 ? 'up' : 'down'">
        <div class="metric-value">{{ (displayMetrics?.total_return_pct ?? 0).toFixed(1) }}%</div><div class="metric-label">总收益</div>
      </div>
      <div class="metric-card">
        <div class="metric-value">{{ (displayMetrics?.win_rate ?? 0).toFixed(0) }}%</div><div class="metric-label">胜率</div>
      </div>
      <div class="metric-card" :class="(displayMetrics?.max_drawdown ?? 0) > 10 ? 'down' : ''">
        <div class="metric-value">{{ (displayMetrics?.max_drawdown ?? 0).toFixed(1) }}%</div><div class="metric-label">最大回撤</div>
      </div>
      <div class="metric-card">
        <div class="metric-value">{{ (displayMetrics?.sharpe_ratio ?? 0).toFixed(2) }}</div><div class="metric-label">夏普比</div>
      </div>
      <div class="metric-card" :class="(displayMetrics?.annual_return ?? 0) >= 0 ? 'up' : 'down'">
        <div class="metric-value">{{ (displayMetrics?.annual_return ?? 0).toFixed(1) }}%</div><div class="metric-label">年化收益</div>
      </div>
      <div class="metric-card">
        <div class="metric-value">{{ (displayMetrics?.sqn ?? 0).toFixed(1) }}</div><div class="metric-label">SQN</div>
      </div>
      <div class="metric-card">
        <div class="metric-value">{{ (displayMetrics?.calmar ?? 0).toFixed(2) }}</div><div class="metric-label">卡尔马</div>
      </div>
      <div class="metric-card">
        <div class="metric-value">{{ displayMetrics?.trade_count ?? 0 }}</div><div class="metric-label">交易次数</div>
      </div>
      <div class="metric-card">
        <div class="metric-value">{{ (displayMetrics?.avg_hold_days ?? 0).toFixed(1) }}</div><div class="metric-label">平均持仓(天)</div>
      </div>
    </div>

    <!-- ③ 走势图（K 线 + 买卖信号，由父级 KlineSignalChart 经 #chart 插槽注入，保持原 DOM 顺序） -->
    <slot name="chart" />

    <PerformanceComparePanel
      v-if="btResult && btConfirmedStock && strategyKey !== 'nine-turn'"
      :compare="perfCompare"
      :loading="perfLoading"
      :snapshot-loading="perfSnapshotLoading"
      :can-snapshot="!!btResult.run_id && !btLoading"
      :notice="perfMessage"
      @snapshot="savePerformanceSnapshot"
    />

    <Spinner v-if="btLoading" />
    <div v-else-if="btError" class="msg-error">{{ btError }}</div>

    <div v-else-if="btResult && strategyKey !== 'nine-turn'" class="bt-results">
      <h4 v-if="btResult.signals.length" class="section-label" style="margin-top:16px">信号与交易记录</h4>
      <div v-if="btResult.signals.length" class="signal-scroll">
        <table class="trade-table">
          <thead><tr><th>日期</th><th v-if="showSignalTime">时间</th><th>方向</th><th>价格</th><th>金额</th><th>持股</th><th>盈亏</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="item in mergedSignals" :key="item.date + item.signal + (item.tradeIdx ?? '') + (item.time ?? '')" :class="{ 'row-skipped': !item.tradeIdx }">
              <td>{{ item.date.slice(4) }}</td>
              <td v-if="showSignalTime">{{ item.time || '--' }}</td>
              <td><span :class="item.signal === 'buy' ? 'sig-buy' : 'sig-sell'">{{ item.signal === 'buy' ? '买入' : '卖出' }}</span></td>
              <td class="sig-price">{{ item.price.toFixed(2) }}</td>
              <td>{{ item.amount || '--' }}</td>
              <td>{{ item.holdDays || '--' }}</td>
              <td :class="item.pnl != null ? (item.pnl >= 0 ? 'up' : 'down') : ''">{{ item.pnl != null ? item.pnl.toFixed(1) + '%' : '--' }}</td>
              <td class="sig-reason">{{ item.reason }}{{ item.skipped ? '（未成交：' + (item.skipReason || '') + '）' : '' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
    <div v-else-if="strategyKey !== 'nine-turn'" class="hint-text">填写参数，点击运行回测查看历史表现</div>

    <!-- 参数抽屉（低频参数收纳；应用时整体上抛并自动回测） -->
    <BacktestParamsDrawer v-model:open="btDrawerOpen" :strategy="strategy" :schemas="btParamSchemas" :base-schemas="btBaseSchemas" :sizing-schemas="btSizingSchemas" :level="level" :bt-mode="btMode" :days="btDays" :commission="btCommission" :cash="btCash" :params="btParams" :defaults="btDefaults" @apply="onDrawerApply" @update:mode="modeValue = $event" />
  </div>
</template>

<script setup lang="ts">
defineOptions({ name: 'BacktestPanel' })
const props = defineProps<{
  /** 当前选中策略 Meta（default_params / timeframe 供参数面板与优化取值初始化） */
  strategy: StrategyMeta | null
  /** 回测级别（父级由策略周期推导：分钟级→'1m'，日线→'1d'） */
  level: string
  /** 神奇九转版本（与 KlineSignalChart 共享） */
  btMode: 'simplified' | 'full'
  /** 当前 K 线数据（KlineSignalChart 上抛，macd-box 前端模拟交易用） */
  kline: KlineData | null
}>()
const emit = defineEmits<{
  (e: 'stock-changed', code: string | null): void
  (e: 'quote-updated', q: Quote | null): void
  (e: 'chart-request', req: { mode?: BtChartMode; macdOn?: boolean }): void
  (e: 'chart-reset', req: { mode: BtChartMode; indicator: Indicator }): void
  (e: 'result', r: BacktestResult | null): void
  (e: 'nav', n: any[]): void
  (e: 'update:mode', m: 'simplified' | 'full'): void
}>()

import { ref, computed, watch, nextTick } from 'vue'
import { runBacktest } from '@/api/strategies'
import type { StrategyMeta, BacktestResult } from '@/api/strategies'
import { createPerformanceSnapshot, getPerformanceCompare } from '@/api/performance'
import type { PerformanceCompare } from '@/api/performance'
import { normalizeStockCode } from '@/utils/stockCode'
import { searchStocks, getQuote } from '@/api/market'
import type { Quote, KlineData } from '@/types'
import type { Indicator } from '@/stores/market'
import { useOperationStore } from '@/stores/operation'
import Spinner from '@/components/common/Spinner.vue'
import BacktestParamsDrawer from './BacktestParamsDrawer.vue'
import PerformanceComparePanel from '@/components/chart/PerformanceComparePanel.vue'
import { buildTradeMarks, BOX_STRATEGIES, INTRADAY_CHART_STRATEGIES } from './constants'
import type { BtChartMode, BtParamSchema, BtParamValues } from './constants'

const opStore = useOperationStore()

const strategyKey = computed(() => props.strategy?.key || '')

// ML 分时纯信号模式（板块策略 key 以 ml- 开头）：表格显示时间列（一天内多个连续买卖点区分）
const showSignalTime = computed(() => strategyKey.value.startsWith('ml-'))

// ── 股票选择 ──
const btStockInput = ref('')
const btConfirmedStock = ref<{ code: string; name: string } | null>(null)
const btSuggestions = ref<Array<{ code: string; name: string }>>([])
const btShowSuggestions = ref(false)
const btInputRef = ref<HTMLInputElement | null>(null)
let suggestTimer: ReturnType<typeof setTimeout> | null = null

const btCash = ref(1000000)
// 1m 级别（分时策略）：默认回测 1 天（240根1分钟K线）；天过大会导致回测超时（32-ML分时策略）
const btDays = ref(props.level === '1m' ? 1 : 240)
const btCommission = ref('0.0001')
let backtestSequence = 0
const btLoading = ref(false)
const btResult = ref<BacktestResult | null>(null)
const btError = ref('')
const perfCompare = ref<PerformanceCompare | null>(null)
const perfLoading = ref(false)
const perfSnapshotLoading = ref(false)
const perfMessage = ref('')
const btQuote = ref<Quote | null>(null)

// 神奇九转版本选择（与 KlineSignalChart 共享同一状态，双向同步）
const modeValue = computed({
  get: () => props.btMode,
  set: (v: 'simplified' | 'full') => emit('update:mode', v),
})

async function confirmStock() {
  const input = btStockInput.value.trim()
  if (!input) return
  let code = input.toUpperCase()
  let name = '未知'
  // 尝试用搜索获取股票名称
  try {
    const r = await searchStocks(input, 5)
    if (r.code === 200 && r.data && r.data.length > 0) {
      const exact = r.data.find((s: any) => s.code.toUpperCase() === code)
      if (exact) { code = exact.code; name = exact.name }
      else { code = r.data[0].code; name = r.data[0].name }
    }
  } catch { /* 静默 */ }
  btConfirmedStock.value = { code, name }
  btStockInput.value = ''
  btShowSuggestions.value = false
  emit('stock-changed', code)
  // 获取实时行情；图表数据由 KlineSignalChart 监听 stock-code 自动拉取
  fetchQuote(code)
}

async function fetchQuote(code: string) {
  btQuote.value = null
  try {
    const r = await getQuote(code)
    if (r.code === 200 && r.data) { btQuote.value = r.data; emit('quote-updated', r.data) }
  } catch { /* 静默 */ }
}

function clearStock() {
  backtestSequence++
  btLoading.value = false
  btConfirmedStock.value = null
  btStockInput.value = ''
  emit('stock-changed', null)
  btQuote.value = null
  emit('quote-updated', null)
  btResult.value = null
  emit('result', null)
  emit('nav', [])
  emit('chart-reset', {
    mode: INTRADAY_CHART_STRATEGIES.has(strategyKey.value) ? 'intraday' : 'kline',
    indicator: 'ma',
  })
  nextTick(() => btInputRef.value?.focus())
}

function pickSuggestion(s: { code: string; name: string }) {
  btConfirmedStock.value = { code: s.code, name: s.name }
  btStockInput.value = ''
  btShowSuggestions.value = false
  emit('stock-changed', s.code)
  fetchQuote(s.code)
}

function onBtStockInput() {
  btShowSuggestions.value = false
  if (suggestTimer) clearTimeout(suggestTimer)
  const v = btStockInput.value.trim()
  if (v.length < 1) { btSuggestions.value = []; return }
  suggestTimer = setTimeout(async () => {
    try {
      const r = await searchStocks(v, 8)
      if (r.code === 200 && r.data) btSuggestions.value = r.data.filter((s: any) => s.code !== (btConfirmedStock.value?.code ?? ''))
      else btSuggestions.value = []
      btShowSuggestions.value = btSuggestions.value.length > 0
    } catch { btSuggestions.value = []; btShowSuggestions.value = false }
  }, 200)
}

function onBtInputFocus() {
  if (btSuggestions.value.length > 0) btShowSuggestions.value = true
}

function onBtInputBlur() {
  // 延迟隐藏，让点击建议项生效
  setTimeout(() => { btShowSuggestions.value = false }, 180)
}

function onBtInputKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter') confirmStock()
}

// ── 策略专属参数 schema（参数抽屉按策略动态渲染，逐策略扩展）──
const PARAM_SCHEMAS: Record<string, BtParamSchema[]> = {
  // 默认值不在此声明：由 watch(props.strategy) 从策略元数据 default_params 取，
  // 故后端调参后前端自动跟随，无需同步改两处。
  'macd-box': [
    { key: 'macd_fast', label: 'MACD 快线周期', type: 'number', min: 2, max: 60, step: 1 },
    { key: 'macd_slow', label: 'MACD 慢线周期', type: 'number', min: 3, max: 120, step: 1 },
    { key: 'macd_signal', label: 'MACD 信号线周期', type: 'number', min: 2, max: 60, step: 1 },
    { key: 'min_bars', label: '最少 K 线数', type: 'number', min: 20, max: 200, step: 5 },
    { key: 'box_expiry', label: '箱体有效根数', type: 'number', min: 1, max: 60, step: 1 },
    { key: 'min_strength', label: '品柱强度门槛(分位)', type: 'number', min: 0, max: 1, step: 0.05 },
    { key: 'min_volume_ratio', label: '顶部放量门槛(倍)', type: 'number', min: 0, max: 5, step: 0.1 },
    { key: 'debounce_bars', label: '防重复间隔(根)', type: 'number', min: 0, max: 60, step: 1 },
  ],
  // macd-box-v2：与 v1 相同的 8 项 + 2 个买点过滤项（0 / 100 即关闭，退化为 v1）
  'macd-box-v2': [
    { key: 'macd_fast', label: 'MACD 快线周期', type: 'number', min: 2, max: 60, step: 1 },
    { key: 'macd_slow', label: 'MACD 慢线周期', type: 'number', min: 3, max: 120, step: 1 },
    { key: 'macd_signal', label: 'MACD 信号线周期', type: 'number', min: 2, max: 60, step: 1 },
    { key: 'min_bars', label: '最少 K 线数', type: 'number', min: 20, max: 200, step: 5 },
    { key: 'box_expiry', label: '箱体有效根数', type: 'number', min: 1, max: 60, step: 1 },
    { key: 'min_strength', label: '品柱强度门槛(分位)', type: 'number', min: 0, max: 1, step: 0.05 },
    { key: 'min_volume_ratio', label: '顶部放量门槛(倍)', type: 'number', min: 0, max: 5, step: 0.1 },
    { key: 'debounce_bars', label: '防重复间隔(根)', type: 'number', min: 0, max: 60, step: 1 },
    { key: 'min_vol_trend', label: '买点量能趋势门槛(5日/20日均量，0 关)', type: 'number', min: 0, max: 5, step: 0.1 },
    { key: 'max_pos_60d', label: '买点位置分位上限(%，100 关)', type: 'number', min: 0, max: 100, step: 5 },
  ],
  'nine-turn': [
    { key: 'compare_period', label: '比较前N根收盘', type: 'number', min: 3, max: 5, step: 1 },
    { key: 'turn_count', label: 'Setup 目标长度', type: 'number', min: 9, max: 13, step: 1 },
    { key: 'countdown_count', label: 'Countdown 目标', type: 'number', min: 13, max: 17, step: 1 },
    { key: 'perfect_setup', label: '完美 Setup 过滤', type: 'bool' },
    { key: 'countdown_deferral', label: '13 vs 8 递延', type: 'bool' },
    { key: 'trend_filter', label: '趋势过滤', type: 'select', options: [
      { value: 'none', label: '无（纯九转）' },
      { value: 'vmap', label: '均价线右侧确认（实验）' },
    ] },
  ],
  // ── 策略移植批次一（spec 79，源自 abu）──
  'adaptive-ma-cross': [
    { key: 'fast', label: '快线周期', type: 'number', min: 3, max: 20, step: 1 },
    { key: 'resample_min', label: '慢线最短周期', type: 'number', min: 5, max: 30, step: 5 },
    { key: 'resample_max', label: '慢线最长周期', type: 'number', min: 30, max: 150, step: 10 },
    { key: 'change_threshold', label: '慢线平稳阈值(%)', type: 'number', min: 0.02, max: 2, step: 0.02 },
    { key: 'resample_days', label: '慢线重算间隔(日)', type: 'number', min: 5, max: 60, step: 5 },
  ],
  'weekday-effect': [
    { key: 'weeks', label: '统计窗口(周)', type: 'number', min: 4, max: 26, step: 2 },
    { key: 'recalc_days', label: '概率重算间隔(日)', type: 'number', min: 5, max: 60, step: 5 },
    { key: 'min_prob', label: '次日上涨概率下限', type: 'number', min: 0.3, max: 0.9, step: 0.05 },
    { key: 'hold_n', label: '出场：跌破前N日最低', type: 'number', min: 3, max: 30, step: 1 },
  ],
  'trend-dip': [
    { key: 'trend_n', label: '长线趋势窗口', type: 'number', min: 20, max: 120, step: 10 },
    { key: 'dip_n', label: '短线回调窗口', type: 'number', min: 3, max: 30, step: 1 },
    { key: 'angle_threshold', label: '长线角度门槛(度)', type: 'number', min: 5, max: 45, step: 5 },
  ],
  'golden-split': [
    { key: 'trend_n', label: '长线窗口(分割位取窗)', type: 'number', min: 20, max: 120, step: 10 },
    { key: 'angle_threshold', label: '长线角度门槛(度)', type: 'number', min: 5, max: 45, step: 5 },
    { key: 'low_level', label: '黄金分割位', type: 'number', min: 0.191, max: 0.618, step: 0.02 },
  ],
}

// ── 通用止盈止损族 schema（71-SPEC：全策略可选叠加，独立分组；0=关闭，
// ATR 周期共用；后端 ABaseStrategy.params 同名参数，默认全 None=关）──
const EXIT_FAMILY_SCHEMAS: BtParamSchema[] = [
  { key: 'stop_loss_atr_n', label: 'ATR止损（入场价-N×ATR，0 关）', type: 'number', min: 0, max: 10, step: 0.5 },
  { key: 'pre_atr_stop_n', label: '单日暴跌止损（跌幅-N×ATR，0 关）', type: 'number', min: 0, max: 10, step: 0.5 },
  { key: 'close_atr_stop_n', label: '利润回撤止盈（高点回撤-N×ATR，0 关）', type: 'number', min: 0, max: 10, step: 0.5 },
  { key: 'sell_break_n', label: 'N日跌破离场（0 关）', type: 'number', min: 0, max: 120, step: 1 },
  { key: 'sell_nday', label: 'N个交易日到期平仓（0 关）', type: 'number', min: 0, max: 250, step: 1 },
  { key: 'atr_period', label: 'ATR 周期（出场族共用）', type: 'number', min: 5, max: 60, step: 1 },
]

const btParams = ref<Record<string, any>>({})
const btParamSchemas = computed(() => PARAM_SCHEMAS[strategyKey.value] || [])
const btBaseSchemas = EXIT_FAMILY_SCHEMAS

// ── 仓位模式 schema（75-SPEC：fixed=比例（默认）/atr=海龟/kelly=凯利/pt=价格位置；
// 后端 AShareSizer.mode + matching.resolve_qty 分支）──
const SIZING_SCHEMAS: BtParamSchema[] = [
  { key: 'sizing_mode', label: '仓位模式', type: 'select', options: [
    { value: 'fixed', label: '固定比例（qty_pct）' },
    { value: 'atr', label: '海龟 ATR 单位' },
    { value: 'kelly', label: '凯利（按胜率/盈亏比）' },
    { value: 'pt', label: '价格位置（低重高轻）' },
  ] },
  { key: 'win_rate', label: '胜率 %（kelly，取最近回测）', type: 'number', min: 0, max: 100, step: 1 },
  { key: 'profit_ratio', label: '盈亏比（kelly）', type: 'number', min: 0, max: 10, step: 0.1 },
  { key: 'kelly_scale', label: '凯利折算（0.5=半凯利）', type: 'number', min: 0.1, max: 1, step: 0.1 },
  { key: 'year_high', label: '一年最高（pt）', type: 'number', min: 0, max: 100000, step: 1 },
  { key: 'year_low', label: '一年最低（pt）', type: 'number', min: 0, max: 100000, step: 1 },
  { key: 'min_pct', label: '仓位下限 %', type: 'number', min: 1, max: 30, step: 1 },
  { key: 'pos_max', label: '仓位上限 %（硬顶）', type: 'number', min: 10, max: 100, step: 5 },
]
const btSizingSchemas = SIZING_SCHEMAS

/** 从策略 default_params 初始化一套参数值（schema 未声明的键不带入） */
function initParams(s: StrategyMeta | null): Record<string, any> {
  const out: Record<string, any> = {}
  for (const sch of PARAM_SCHEMAS[s?.key || ''] || []) {
    out[sch.key] = s?.default_params?.[sch.key] ?? (sch.type === 'bool' ? false : (sch.type === 'number' ? 0 : ''))
  }
  // 通用出场族：默认全 0（关），ATR 周期 14（与后端 ABaseStrategy 默认一致）
  for (const sch of btBaseSchemas) {
    out[sch.key] = s?.default_params?.[sch.key] ?? (sch.key === 'atr_period' ? 14 : 0)
  }
  // 仓位模式：默认 fixed（既有行为），kelly/pt 参数缺省 0（后端保底）
  for (const sch of btSizingSchemas) {
    out[sch.key] = s?.default_params?.[sch.key] ?? (sch.type === 'select' ? 'fixed' : 0)
  }
  return out
}

// ── 参数按策略记忆（localStorage）：低频参数改动后下次切回自动带出 ──
const paramStoreKey = (key: string) => `qtrader_bt_params:${key}`
function loadSavedBtParams(key: string): BtParamValues | null {
  try {
    const raw = localStorage.getItem(paramStoreKey(key))
    return raw ? (JSON.parse(raw) as BtParamValues) : null
  } catch { return null }
}
function saveBtParams(key: string, v: BtParamValues) {
  try { localStorage.setItem(paramStoreKey(key), JSON.stringify(v)) } catch { /* 存储不可用静默跳过 */ }
}

// ── 参数抽屉（方案A：低频参数收进抽屉，应用时整体上抛并回测）──
const btDrawerOpen = ref(false)
const btDefaults = computed<BtParamValues>(() => ({
  days: props.level === '1m' ? 1 : 240,
  commission: '0.0001',
  cash: 1000000,
  params: initParams(props.strategy),
}))

function onDrawerApply(v: BtParamValues) {
  btDays.value = v.days
  btCommission.value = v.commission
  btCash.value = v.cash
  btParams.value = v.params
  doBacktest()   // 「应用并回测」：应用即跑
}

// ── 天数快捷档位（点选即设；已有结果时立即重跑）──
const dayChips = computed(() => props.level === '1m'
  ? [{ v: 1, label: '1日' }, { v: 3, label: '3日' }, { v: 5, label: '5日' }]
  : [{ v: 120, label: '120日' }, { v: 240, label: '240日' }, { v: 500, label: '500日' }, { v: 1000, label: '1000日' }])

function pickDays(v: number) {
  if (btDays.value === v) return
  btDays.value = v
  if (btResult.value) doBacktest()
}

// ── 参数摘要（工具条 chip：可见当前口径，不点开也能核对）──
const COMMISSION_SHORT: Record<string, string> = { '0.0001': '万1', '0.0002': '万2', '0.0003': '万3', '0.0005': '万5' }
const paramsSummary = computed(() => {
  const p = btParams.value
  const c = COMMISSION_SHORT[btCommission.value] || btCommission.value
  if ('macd_fast' in p && 'macd_slow' in p && 'macd_signal' in p) {
    return `MACD ${p.macd_fast}/${p.macd_slow}/${p.macd_signal} · ${c}`
  }
  const n = btParamSchemas.value.length
  return (n ? `${n}项参数 · ` : '') + c
})

function emptyPerfCompare(message: string): PerformanceCompare {
  const emptySeries = (source: 'real' | 'backtest') => ({
    source, days: 90, points: 0, start: null, end: null,
    return_pct: null, nav: [],
  })
  return { days: 90, real: emptySeries('real'), backtest: emptySeries('backtest'), error: message }
}

async function loadPerformanceCompare(): Promise<void> {
  const code = normalizeStockCode(btConfirmedStock.value?.code)
  if (!strategyKey.value || !code) return
  perfLoading.value = true
  try {
    const r = await getPerformanceCompare({
      days: 90, strategy_key: strategyKey.value, stock_code: code,
    })
    perfCompare.value = r.code === 200
      ? r.data
      : emptyPerfCompare(r.message || '净值对比读取失败')
  } catch (e: any) {
    perfCompare.value = emptyPerfCompare(e?.response?.data?.message || e.message || '净值对比读取失败')
  } finally {
    perfLoading.value = false
  }
}

async function savePerformanceSnapshot(): Promise<void> {
  const runId = btResult.value?.run_id
  if (!runId || perfSnapshotLoading.value) return
  perfSnapshotLoading.value = true
  perfMessage.value = ''
  try {
    const r = await createPerformanceSnapshot({ run_id: runId })
    if (runId !== btResult.value?.run_id) return
    if (r.code === 200 && !r.data?.error) {
      perfMessage.value = `已记录 ${r.data?.saved ?? 0} 条净值快照`
      await loadPerformanceCompare()
    } else {
      perfMessage.value = r.data?.error || r.message || '净值快照记录失败'
    }
  } catch (e: any) {
    perfMessage.value = e?.response?.data?.error || e.message || '净值快照记录失败'
  } finally {
    perfSnapshotLoading.value = false
  }
}

async function doBacktest() {
  const code = normalizeStockCode(btConfirmedStock.value?.code)
  if (!strategyKey.value || !code) return
  // 按策略记忆当前整套参数（回测失败也保存——这是用户明确表达过的意图）
  saveBtParams(strategyKey.value, {
    days: btDays.value, commission: btCommission.value,
    cash: btCash.value, params: { ...btParams.value },
  })
  const sequence = ++backtestSequence
  btLoading.value = true; btResult.value = null; btError.value = ''
  const opId = opStore.start(`正在执行${strategyKey.value}策略回测`, 'ui')
  try {
    const count = props.level === '1m' ? btDays.value * 240 : btDays.value
    // 组装回测参数：系统字段 + 策略专属参数（schema 动态渲染）+ 通用出场族（71-SPEC）+ nine-turn mode
    const btParamsPayload: Record<string, any> = { period: props.level, commission: parseFloat(btCommission.value) }
    for (const s of PARAM_SCHEMAS[strategyKey.value] || []) btParamsPayload[s.key] = btParams.value[s.key]
    for (const s of btBaseSchemas) btParamsPayload[s.key] = btParams.value[s.key]
    for (const s of btSizingSchemas) {
      // sizing：仅非默认值上抛（fixed/0 不发，减少 params 体积与歧义）
      const v = btParams.value[s.key]
      if (v !== undefined && v !== null && v !== '' && v !== 0 && v !== 'fixed') {
        btParamsPayload[s.key] = v
      }
    }
    if (strategyKey.value === 'nine-turn') btParamsPayload.mode = props.btMode
    const r = await runBacktest({ strategy_key: strategyKey.value, stock_code: code, count, cash: btCash.value, params: btParamsPayload })
    if (sequence !== backtestSequence || code !== normalizeStockCode(btConfirmedStock.value?.code)) {
      opStore.complete(opId, '回测请求已结束')
      return
    }
    if (r.code === 200) {
      btResult.value = r.data
      emit('result', r.data)
      opStore.complete(opId, '策略回测完成')
      perfMessage.value = r.data.storage_error || ''
      void loadPerformanceCompare()
    } else {
      btError.value = r.message || '回测失败'
      opStore.fail(opId, r.message || '回测失败')
    }
    // intraday-t 策略自动切分时图 + MACDFS（图表数据由 KlineSignalChart 按 chart-mode 变化拉取）
    if (strategyKey.value === 'intraday-t') {
      emit('chart-request', { mode: 'intraday', macdOn: true })
    }
    // nine-turn 策略自动切分时图（分时图显示双版本九转）
    if (strategyKey.value === 'nine-turn') {
      emit('chart-request', { mode: 'intraday', macdOn: false })
    }
  } catch (e: any) {
    const message = e?.response?.data?.error || e.message || '请求失败'
    if (sequence === backtestSequence) btError.value = message
    opStore.fail(opId, message)
  } finally {
    if (sequence === backtestSequence) btLoading.value = false
  }
}

// 策略切换：初始化策略专属参数（优先恢复该策略上次使用的记忆值），并清空上一策略的回测产物。
// 说明：原实现注释为「btResult 保留不清」，实测会串台——面板内部的 btResult
// 驱动「信号与交易记录」表格，父级的 btResult 驱动图表标记，两者都留着旧策略
// 的数据，就会出现「图表已标记新策略、表格还是旧策略」的不一致。
// immediate 回调在 setup 期同步执行，必须放在上方所有被引用 ref 声明之后。
watch(() => props.strategy, (s) => {
  backtestSequence++
  btLoading.value = false
  const key = s?.key || ''
  btParams.value = initParams(s)
  // 天数：优先用该策略的记忆值；无记忆回到默认（1m 默认 1 天，大天数回测会超时）
  const saved = key ? loadSavedBtParams(key) : null
  btDays.value = saved && typeof saved.days === 'number' && saved.days > 0
    ? saved.days
    : (props.level === '1m' ? 1 : 240)
  if (saved) {
    if (typeof saved.commission === 'string') btCommission.value = saved.commission
    if (typeof saved.cash === 'number' && saved.cash >= 10000) btCash.value = saved.cash
    if (saved.params && typeof saved.params === 'object') {
      for (const sch of PARAM_SCHEMAS[key] || []) {
        if (sch.key in saved.params) btParams.value[sch.key] = saved.params[sch.key]
      }
    }
  }
  btResult.value = null
  btError.value = ''
  perfCompare.value = null
  perfMessage.value = ''
  emit('result', null)
  emit('nav', [])
}, { immediate: true })

// ── 合并信号与交易 ──
const mergedSignals = computed(() => {
  const result = btResult.value
  if (!result) return []
  if (BOX_STRATEGIES.has(strategyKey.value)) {
    // 箱体类（macd-box / v2）: pin_signals + 前端模拟交易
    const simTrades = btPinTrades.value || []
    const sorted = (result.pin_signals || []).slice().sort((a: any, b: any) => a.date.localeCompare(b.date))
    let buyN = 0, sellN = 0
    return sorted.map((s: any) => {
      const isBuy = s.type === 'buy'
      const t = isBuy ? simTrades[buyN] : simTrades[sellN]
      if (isBuy && t) buyN++
      if (!isBuy && t) sellN++
      const price = isBuy ? (t?.entry_price ?? 0) : (t?.exit_price ?? 0)
      const holdStr = !isBuy && t?.hold_days != null ? t.hold_days + '天' : '--'
      return {
        date: s.date,
        signal: isBuy ? 'buy' : 'sell',
        price: Math.round(price * 100) / 100,
        reason: `箱体突破${isBuy ? '买入' : '卖出'}信号 强度=${s.strength}`,
        amount: isBuy ? '--' : (t ? (t.ret_pct > 0 ? '+' : '') + t.ret_pct.toFixed(2) + '%' : '--'),
        holdDays: holdStr,
        pnl: !isBuy && t?.ret_pct != null ? Math.round(t.ret_pct * 100) / 100 : null,
        skipped: !t,
        tradeIdx: t ? (isBuy ? buyN : sellN) : null,
      }
    })
  }
  // 其他策略：用 signals + trades 匹配
  const signals = result.signals || []
  const trades = result.trades || []

  // 1m 纯信号策略（ML板块 strategyKey 以 ml- 开头）：直接展示所有买卖点信号，不算盈亏
  if (strategyKey.value.startsWith('ml-') && result.signals?.length) {
    const rows: any[] = []
    result.signals.forEach((sig: any, i: number) => {
      const isBuy = sig.signal === 'buy'
      rows.push({
        date: sig.date, signal: sig.signal, price: Math.round(sig.price * 100) / 100,
        time: sig.time || '',
        amount: sig.confidence != null ? `置信度 ${(sig.confidence * 100).toFixed(0)}%` : null,
        holdDays: null, pnl: null,
        reason: sig.reason || (isBuy ? 'ML买入' : 'ML卖出'),
        skipped: false, tradeIdx: i + 1,
      })
    })
    return rows
  }

  const entryMap = new Map<string, any>()
  const exitMap = new Map<string, any>()
  for (const t of trades) {
    entryMap.set(t.entry_date, t)
    exitMap.set(t.exit_date, t)
  }
  return signals
    .map((sig: any, index: number) => {
      const isBuy = sig.signal === 'buy'
      const t = isBuy ? entryMap.get(sig.date) : exitMap.get(sig.date)
      if (t) {
        return {
          ...sig, tradeIdx: index + 1,
          amount: isBuy ? '¥' + (t.entry_price * t.qty).toLocaleString() : '¥' + (t.exit_price * t.qty).toLocaleString(),
          holdDays: t.hold_days + '天', pnl: t.pnl_pct, skipped: false,
        }
      }
      let skipReason = isBuy
        ? '已有持仓/涨跌停'
        : '无持仓/涨跌停无法卖出'
      return { ...sig, tradeIdx: null, amount: null, holdDays: null, pnl: null, skipped: true, skipReason }
    })
    .sort((a: any, b: any) => a.date.localeCompare(b.date))
})

// ── macd-box: 纯信号胜率/盈亏比（无资金/仓位/手续费）──
const btPinTrades = ref<any[]>([])
const tradeMarks = computed(() => buildTradeMarks(btResult.value, strategyKey.value))

watch([() => btResult.value, () => props.kline, tradeMarks], ([result, kline, marks]) => {
  if (!result || !BOX_STRATEGIES.has(strategyKey.value) || !kline || !marks.length) {
    btPinTrades.value = []; return
  }
  const dates = kline.dates.map(String)
  const closes = kline.close
  const opens = kline.open
  let entryPrice = 0, entryIdx = -1
  const trades: any[] = []

  for (let i = 0; i < dates.length; i++) {
    const d = dates[i], cp = closes[i]
    const sig = marks.find((s: any) => s.date === d)

    // 买入信号（空仓时）
    if (sig && sig.signal === 'buy' && entryIdx < 0) {
      entryPrice = cp; entryIdx = i
    }
    // 卖出信号（持仓时）：次日开盘价执行
    if (sig && sig.signal === 'sell' && entryIdx >= 0) {
      const exitIdx = i + 1 < dates.length ? i + 1 : i
      const exitPrice = exitIdx !== i ? opens[exitIdx] : cp
      const ret = (exitPrice - entryPrice) / entryPrice
      trades.push({ entry_price: entryPrice, exit_price: exitPrice, ret_pct: ret * 100, hold_days: exitIdx - entryIdx })
      entryIdx = -1
    }
  }
  // 期末仍有持仓按最后收盘价平仓
  if (entryIdx >= 0 && dates.length > 0) {
    const lp = closes[dates.length - 1]
    const ret = (lp - entryPrice) / entryPrice
    trades.push({ entry_price: entryPrice, exit_price: lp, ret_pct: ret * 100 })
  }

  btPinTrades.value = trades
}, { deep: true })

// 账户净值和绩效取自本次撮合结果，与归档的净值快照使用同一口径。
const displayNav = computed(() => btResult.value?.nav || [])
const displayMetrics = computed(() => btResult.value?.metrics)
watch(displayNav, (n) => emit('nav', n), { immediate: true })
</script>

<style scoped>
/* ── ① 单行工具条（sticky 置顶：滚动看结果时随时可再跑；top 让出策略页 sticky tab 行的高度，两行堆叠不互相遮挡） ── */
.bt-toolbar { position: sticky; top: 36px; z-index: 20; display: flex; align-items: center; flex-wrap: wrap; gap: 10px; background: #fff; border: 1px solid #e8e8e8; border-radius: 10px; padding: 10px 14px; margin-bottom: 14px; box-shadow: 0 3px 10px rgba(20, 40, 80, 0.06); }
.bt-toolbar-hint { color: #bbb; font-size: 12.5px; }
.bt-quote-inline { display: inline-flex; align-items: baseline; gap: 6px; font-family: monospace; }
.bt-quote-inline b { font-size: 17px; }
.bt-quote-inline span { font-size: 13px; }
.bt-quote-inline .up, .bt-quote-inline b.up { color: #d32f2f; }
.bt-quote-inline .down, .bt-quote-inline b.down { color: #2e7d32; }
.bt-toolbar-sep { width: 1px; height: 20px; background: #e8e8e8; }
.bt-params-chip { border: 1px dashed #b9c4d4; background: #fff; color: #4a5a72; border-radius: 18px; padding: 6px 13px; font-size: 12.5px; cursor: pointer; }
.bt-params-chip:hover { border-color: #1a73e8; color: #1a73e8; }
.bt-day-chips { display: inline-flex; gap: 6px; }
.bt-day-chip { border: 1px solid #d7dee8; background: #fff; border-radius: 16px; padding: 5px 11px; font-size: 12.5px; color: #4a5a72; cursor: pointer; }
.bt-day-chip.on { background: #1a73e8; border-color: #1a73e8; color: #fff; }
.bt-run-btn { margin-left: auto; padding: 8px 22px !important; font-size: 13.5px; }
@media (max-width: 1024px) { .bt-toolbar { position: static; } }

/* ── 股票选择（工具条内） ── */
.stock-input-wrap { position: relative; display: inline-flex; gap: 6px; align-items: stretch; }
.stock-input { width: 170px; padding: 6px 10px; border: 1px solid #ddd; border-radius: 6px; font-size: 13px; background: #fff; }
.btn-confirm { padding: 0 14px; background: #1a73e8; color: #fff; border: none; border-radius: 6px; font-size: 12px; cursor: pointer; white-space: nowrap; }
.btn-confirm:disabled { opacity: 0.4; cursor: not-allowed; }
.suggest-dropdown { position: absolute; top: 100%; left: 0; right: 56px; margin: 2px 0 0; padding: 4px 0; list-style: none; background: #fff; border: 1px solid #ddd; border-radius: 6px; box-shadow: 0 4px 12px rgba(0,0,0,0.1); z-index: 100; max-height: 220px; overflow-y: auto; }
.suggest-dropdown li { display: flex; justify-content: space-between; padding: 6px 12px; cursor: pointer; font-size: 12px; }
.suggest-dropdown li:hover { background: #f0f0f0; }
.sug-name { color: #333; }
.sug-code { color: #999; font-family: monospace; }
.stock-bubble { display: inline-flex; align-items: center; gap: 8px; padding: 6px 14px; background: #e8f0fe; border: 1px solid #c5d9f7; border-radius: 20px; font-size: 14px; cursor: default; user-select: none; }
.stock-bubble-name { color: #1a73e8; font-weight: 600; }
.stock-bubble-code { color: #666; font-family: monospace; font-size: 13px; }
.stock-bubble-remove { display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px; border-radius: 50%; font-size: 15px; line-height: 1; color: #999; cursor: pointer; margin-left: 4px; }
.stock-bubble-remove:hover { background: #d0ddf7; color: #333; }

/* ── ② 指标条（图表上方） ── */
.metrics-row { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
.metric-card { flex: 1; min-width: 80px; padding: 10px 12px; border-radius: 8px; background: #f8f9fa; text-align: center; }
.metric-card.up { background: #fff5f5; }
.metric-card.down { background: #f0fdf4; }
.metric-value { font-size: 18px; font-weight: 700; font-family: monospace; }
.metric-card.up .metric-value { color: #d32f2f; }
.metric-card.down .metric-value { color: #2e7d32; }
.metric-label { font-size: 11px; color: #888; margin-top: 2px; }

/* ── 信号与交易记录 ── */
.section-label { font-size: 13px; font-weight: 600; margin: 0 0 6px 0; color: #444; }
.sig-buy { color: #d32f2f; font-weight: 600; }
.sig-sell { color: #2e7d32; font-weight: 600; min-width: 40px; }
.sig-sell-stop { color: #c0392b; font-weight: 700; }
.sig-price { font-family: monospace; min-width: 60px; text-align: right; }
.sig-reason { color: #888; max-width: 300px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.row-skipped { opacity: 0.5; }
.row-skipped .sig-reason { color: #bbb; }
.signal-scroll { max-height: 360px; overflow-y: auto; border: 1px solid #f0f0f0; border-radius: 6px; }
.signal-scroll table { margin-top: 0; }
.signal-scroll thead { position: sticky; top: 0; z-index: 1; }
.signal-scroll thead th { background: #f5f5f5; }
.trade-table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 8px; }
.trade-table th { text-align: left; padding: 6px 8px; background: #f5f5f5; font-weight: 600; white-space: nowrap; }
.trade-table td { padding: 6px 8px; border-bottom: 1px solid #f0f0f0; white-space: nowrap; }
.trade-table .up { color: #d32f2f; }
.trade-table .down { color: #2e7d32; }
.input, .select { padding: 6px 10px; border: 1px solid #ddd; border-radius: 6px; font-size: 13px; background: #fff; }
.select { cursor: pointer; }
.btn-primary { padding: 6px 20px; border: none; border-radius: 6px; font-size: 13px; cursor: pointer; background: #1a73e8; color: #fff; }
.btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }
.hint-text { color: #bbb; font-size: 13px; padding: 30px 0; }
.msg-error { color: #d32f2f; font-size: 12px; padding: 6px 0; }
</style>
