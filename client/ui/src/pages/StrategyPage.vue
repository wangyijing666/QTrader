<template>
  <div class="strategy-layout">
    <aside class="sidebar">
      <div class="sidebar-header">
        <strong>策略库</strong>
        <span v-if="counts" class="sidebar-count">{{ counts.total }}</span>
      </div>
      <Spinner v-if="loading" />
      <div v-else class="strategy-tree">
        <div v-for="group in groupedList" :key="group.title" class="tree-group">
          <div class="tree-group-title">{{ group.title }}</div>
          <div v-for="s in group.items" :key="s.key" :class="['tree-item', { active: selectedKey === s.key }]" @click="selectStrategy(s.key)">
            <div class="tree-item-name">{{ s.name }}</div>
            <div class="tree-item-meta">
              <span class="tag-builtin">内置</span>
              <span class="tag-kind">{{ s.kind === 'price_target' ? '价位' : '指标' }}</span>
            </div>
          </div>
        </div>
        <div v-if="list.length === 0" class="tree-empty">暂无策略</div>
      </div>
    </aside>

    <section class="content" aria-label="策略内容">
      <div v-if="!selectedKey" class="placeholder">
        <div class="placeholder-icon">&#9776;</div>
        <div class="placeholder-text">从左侧选择一个策略</div>
      </div>

      <template v-else>
        <div class="tab-bar">
          <button :class="['tab-btn', { active: activeTab === 'meta' }]" @click="activeTab = 'meta'">策略说明</button>
          <button :class="['tab-btn', { active: activeTab === 'backtest' }]" @click="activeTab = 'backtest'">策略回测</button>
          <button :class="['tab-btn', { active: activeTab === 'code' }]" @click="activeTab = 'code'">策略代码</button>
          <button :class="['tab-btn', { active: activeTab === 'scan' }]" @click="activeTab = 'scan'">策略选股</button>
        </div>

        <!-- 策略说明 + 策略代码（子组件内部按 activeTab 切换显示，状态随切换保留） -->
        <StrategyInfo :strategy-key="selectedKey" :active-tab="activeTab" />

        <!-- 策略回测（股票选择 + 参数 + 执行 + 结果；走势图经 #chart 插槽注入） -->
        <div v-show="activeTab === 'backtest'" class="tab-content">
          <BacktestPanel
            :strategy="currentStrategy"
            :level="btLevel"
            :bt-mode="btMode"
            :kline="klineData"
            @stock-changed="stockCode = $event || ''"
            @quote-updated="chartQuote = $event"
            @chart-request="applyChartRequest"
            @chart-reset="applyChartReset"
            @result="btResult = $event"
            @nav="navData = $event"
            @update:mode="btMode = $event"
          >
            <template #chart>
              <!-- 走势图（K 线 + 买卖信号；数据按已确认股票 + 图表模式自拉取） -->
              <KlineSignalChart
                :strategy-key="selectedKey"
                :stock-code="stockCode"
                :chart-mode="btChartMode"
                :indicator="btIndicator"
                :macd-on="btMacdOn"
                :bt-mode="btMode"
                :result="btResult"
                :nav="navData"
                :quote="chartQuote"
                @update:chart-mode="btChartMode = $event"
                @update:indicator="btIndicator = $event"
                @update:macd-on="btMacdOn = $event"
                @update:mode="btMode = $event"
                @update:kline="klineData = $event"
              />
            </template>
          </BacktestPanel>
        </div>

        <!-- 策略选股（全市场扫描；仅提供纯函数扫描入口的策略可用） -->
        <div v-show="activeTab === 'scan'" class="tab-content">
          <StrategyScanPanel :strategy-key="selectedKey" />
        </div>
      </template>
    </section>
  </div>
</template>

<script setup lang="ts">
defineOptions({ name: 'StrategyPage' })
import { ref, computed, onMounted } from 'vue'
import { getStrategyList, getStrategyCounts } from '@/api/strategies'
import type { StrategyMeta, BacktestResult } from '@/api/strategies'
import type { Quote, KlineData } from '@/types'
import type { Indicator } from '@/stores/market'
import { useOperationStore } from '@/stores/operation'
import Spinner from '@/components/common/Spinner.vue'
import StrategyInfo from './strategy/StrategyInfo.vue'
import BacktestPanel from './strategy/BacktestPanel.vue'
import StrategyScanPanel from './strategy/StrategyScanPanel.vue'
import KlineSignalChart from './strategy/KlineSignalChart.vue'
import type { BtChartMode } from './strategy/constants'
import { BOX_STRATEGIES, INTRADAY_CHART_STRATEGIES } from './strategy/constants'

const opStore = useOperationStore()

const list = ref<StrategyMeta[]>([])
const counts = ref<{ total: number; builtin: number; user: number } | null>(null)
const loading = ref(true)

// 左侧策略库分组：分钟级周期（timeframe 以 m 结尾）归「分时」，其余归「日K」
const groupedList = computed(() => {
  const isIntraday = (t: string) => t.toLowerCase().endsWith('m')
  const daily = list.value.filter(s => !isIntraday(s.timeframe))
  const intraday = list.value.filter(s => isIntraday(s.timeframe))
  return [
    { title: '日K', items: daily },
    { title: '分时', items: intraday },
  ]
})

// 当前选中策略 Meta（传给 BacktestPanel 初始化参数面板）
const currentStrategy = computed(() => list.value.find(s => s.key === selectedKey.value) || null)

onMounted(async () => {
  const opId = opStore.start('正在加载策略列表', 'ui')
  try {
    const [lr, cr] = await Promise.all([getStrategyList(), getStrategyCounts()])
    if (lr.code === 200) list.value = lr.data
    if (cr.code === 200) counts.value = cr.data
    opStore.complete(opId, '策略列表加载完成')
  } catch { opStore.fail(opId, '策略列表加载失败') } finally { loading.value = false }
})

const activeTab = ref<'meta' | 'backtest' | 'code' | 'scan'>('backtest')
const selectedKey = ref('')

// ── 回测级别：与策略周期对应（分钟级策略 → 1m，日线策略 → 1d），BacktestPanel 用于天数换算 ──
const btLevel = ref('1d')

// ── 走势分析共享状态（chart-request 由 BacktestPanel 触发、update:* 由 KlineSignalChart 反馈）──
const btChartMode = ref<BtChartMode>('kline')
const btIndicator = ref<Indicator>('ma')
const btMacdOn = ref(false)
const btMode = ref<'simplified' | 'full'>('simplified')  // 神奇九转版本（回测参数 + 分时图九转显示）

// 子组件间数据桥：BacktestPanel ↔ KlineSignalChart
const stockCode = ref('')                // 已确认股票代码（BacktestPanel → KlineSignalChart）
const chartQuote = ref<Quote | null>(null)  // 实时行情（BacktestPanel → KlineSignalChart）
const btResult = ref<BacktestResult | null>(null)  // 回测结果（BacktestPanel → KlineSignalChart）
const navData = ref<any[]>([])           // 净值序列（BacktestPanel 计算 displayNav → KlineSignalChart）
const klineData = ref<KlineData | null>(null)     // 当前 K 线（KlineSignalChart → BacktestPanel macd-box 模拟交易）

function selectStrategy(key: string) {
  if (selectedKey.value === key) return
  selectedKey.value = key; activeTab.value = 'backtest'
  // 清空上一策略的回测产物：否则图表会拿「旧 result + 新 strategyKey」组合渲染
  // （用 A 的买卖点/形态标注/净值曲线去配 B 的指标面板），表现为切换后标记串台
  btResult.value = null
  navData.value = []
  klineData.value = null
  // 回测级别与策略周期对应：分钟级策略（timeframe 以 m 结尾）→ 分钟回测，日线策略 → 日K回测
  const meta = list.value.find(s => s.key === key)
  btLevel.value = meta?.timeframe.toLowerCase().endsWith('m') ? '1m' : '1d'
  // 图表默认模式按策略切换（intraday-t 分时图 / nine-turn 分时图 / macd-cross→MACD 面板 / ...）
  if (key === 'intraday-t') {
    btIndicator.value = 'macd'
    btChartMode.value = 'intraday'
    btMacdOn.value = true
  } else if (key === 'nine-turn') {
    // 神奇九转：默认切分时图显示双版本九转（对齐个股详情分时图）
    btIndicator.value = 'ma'
    btChartMode.value = 'intraday'
    btMacdOn.value = false
  } else if (key === 'macd-cross') {
    // MACD 金叉死叉：默认切到 MACD 下方面板查看 DIF/DEA 交叉
    btIndicator.value = 'macd'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  } else if (key === 'rsi-14') {
    // RSI 超买超卖：默认切到 RSI 下方面板查看超买/超卖穿越
    btIndicator.value = 'rsi'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  } else if (key === 'boll-band') {
    // 布林带：默认切到 BOLL 通道叠加（三线在主图，非下方面板）
    btIndicator.value = 'boll'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  } else if (key === 'bias') {
    // 乖离率：默认切到 BIAS 下方面板查看超跌/超涨穿越
    btIndicator.value = 'bias'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  } else if (key === 'momentum') {
    // 动量：默认切到 ROC 下方面板查看动量上穿/下穿
    btIndicator.value = 'roc'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  } else if (INTRADAY_CHART_STRATEGIES.has(key)) {
    // spec 66 新增日内策略（opening-range/dual-thrust/vwap-*/intraday-momentum）：
    // 默认切分时图（1m 数据按时间轴定位买卖点，指标用默认 MA 面板）
    btIndicator.value = 'ma'
    btChartMode.value = 'intraday'
    btMacdOn.value = false
  } else if (BOX_STRATEGIES.has(key)) {
    // MACD 箱体（含 v2）：K 线图只保留 MACD 指标（DIF/DEA/柱 + 箱体突破）
    btIndicator.value = 'macd'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  } else {
    btIndicator.value = 'ma'
    btChartMode.value = 'kline'
    btMacdOn.value = false
  }
}

// BacktestPanel 请求切换图表模式（回测完成后 intraday-t/nine-turn 自动切分时图）
function applyChartRequest(req: { mode?: BtChartMode; macdOn?: boolean }) {
  if (req.mode) btChartMode.value = req.mode
  if (req.macdOn != null) btMacdOn.value = req.macdOn
}

// BacktestPanel 清除股票时重置图表默认模式/指标
function applyChartReset(req: { mode: BtChartMode; indicator: Indicator }) {
  btChartMode.value = req.mode
  btIndicator.value = req.indicator
}
</script>

<style scoped>
.strategy-layout { display: flex; height: calc(100vh - 56px); overflow: hidden; }
.sidebar { width: 220px; border-right: 1px solid #e8e8e8; display: flex; flex-direction: column; background: #fafafa; overflow-y: auto; }
.sidebar-header { padding: 14px 16px 10px; font-size: 13px; display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid #e8e8e8; }
.sidebar-count { font-size: 11px; color: #999; background: #eee; padding: 1px 8px; border-radius: 8px; }
.strategy-tree { flex: 1; overflow-y: auto; padding: 8px 0; }
.tree-group { background: #fff; border: 1px solid #e8e8e8; border-radius: 8px; margin: 0 8px 10px; overflow: hidden; }
.tree-group-title { padding: 7px 12px; font-size: 11px; font-weight: 600; color: #666; background: #f5f5f5; border-bottom: 1px solid #eee; letter-spacing: 1px; }
.tree-item { padding: 10px 16px; cursor: pointer; border-left: 3px solid transparent; transition: background 0.1s; }
.tree-item:hover { background: #f0f0f0; }
.tree-item.active { background: #e8f0fe; border-left-color: #1a73e8; }
.tree-item-name { font-size: 13px; font-weight: 500; }
.tree-item-meta { display: flex; gap: 4px; margin-top: 3px; }
.tag-builtin, .tag-kind { font-size: 10px; padding: 0 5px; border-radius: 4px; background: #eee; color: #888; }
.tag-builtin { background: #e3f2fd; color: #1565c0; }
.tag-kind { background: #e8f5e9; color: #388e3c; }
.tree-empty { text-align: center; padding: 30px; color: #bbb; font-size: 13px; }
.content { flex: 1; overflow-y: auto; padding: 20px 24px; }
/* tab 行 sticky 置顶：滚动查看回测图/交易表时，策略说明/回测/代码/选股入口始终可见
   （背景必须不透明，否则内容从标签下滚过时透出文字） */
.tab-bar { position: sticky; top: 0; z-index: 25; background: #fff; display: flex; gap: 0; margin-bottom: 16px; border-bottom: 1px solid #e0e0e0; flex-wrap: nowrap; overflow-x: auto; }
.tab-btn { padding: 8px 24px; background: none; border: none; border-bottom: 2px solid transparent; font-size: 13px; cursor: pointer; color: #666; transition: all 0.12s; flex-shrink: 0; white-space: nowrap; }
.tab-btn:hover { color: #333; }
.tab-btn.active { color: #1a73e8; border-bottom-color: #1a73e8; font-weight: 600; }
.tab-content { min-height: 200px; }
.placeholder { display: flex; flex-direction: column; align-items: center; justify-content: center; height: 300px; color: #ccc; }
.placeholder-icon { font-size: 48px; margin-bottom: 12px; }
.placeholder-text { font-size: 14px; }
</style>
