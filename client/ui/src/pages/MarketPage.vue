<script setup lang="ts">
defineOptions({ name: 'MarketPage' })
/**
 * 行情查询页 — 大盘概览/市场情绪/市场环境/涨跌停全景/财经日历
 *
 * 各区块已拆分为 market/ 下的独立子组件：
 *   OverviewSection   大盘指数 + 涨跌分布
 *   SentimentSection  市场情绪仪表盘（§12.3）
 *   MarketEnvSection  市场环境（全市场 ADX 分布）
 *   LimitUpDownSection 涨跌停全景（含板块 tab 与批量对比/板块详情弹窗）
 *   CalendarSection   财经日历（§18）
 *
 * 本页只负责页面级编排：
 *   骨架屏（方案 D） + 市场状态轮询 + 渐进式串行加载（符合 QMT 串行限制）
 *   + 交易时段 3 分钟自动刷新。各子组件通过 defineExpose 暴露 load/loadSectors，
 *   由本页统一串行调度。请求超时由各 API 控制，避免界面超时重试时原请求仍在运行。
 * 注：原前端 3 分钟缓存由后端 scan_cache（交易 30~60s / 非交易 600s TTL）承接，本页不再二次缓存。
 */
import { nextTick, reactive, ref, onActivated, onDeactivated, onUnmounted } from 'vue'
import type { Ref } from 'vue'
import { getMarketStatus } from '@/api/market'
import { useOperationStore } from '@/stores/operation'
import OverviewSection from './market/OverviewSection.vue'
import SentimentSection from './market/SentimentSection.vue'
import MarketEnvSection from './market/MarketEnvSection.vue'
import LimitUpDownSection from './market/LimitUpDownSection.vue'
import MarketDataSection from './market/MarketDataSection.vue'
import CalendarSection from './market/CalendarSection.vue'

const opStore = useOperationStore()

// ── 区块子组件引用（defineExpose 暴露 load/loadSectors，本页统一编排加载） ──
const overviewSection = ref<InstanceType<typeof OverviewSection> | null>(null)
const sentimentSection = ref<InstanceType<typeof SentimentSection> | null>(null)
const envSection = ref<InstanceType<typeof MarketEnvSection> | null>(null)
const limitSection = ref<InstanceType<typeof LimitUpDownSection> | null>(null)
const calendarSection = ref<InstanceType<typeof CalendarSection> | null>(null)

type SectionKey = 'overview' | 'sentiment' | 'env' | 'limitUpDown' | 'calendar'

const SECTION_TASKS: Record<SectionKey, string> = {
  overview: '大盘概览', sentiment: '市场情绪', env: '市场环境',
  limitUpDown: '涨跌停全景', calendar: '财经日历',
}

const overviewHost = ref<HTMLElement | null>(null)
const sentimentHost = ref<HTMLElement | null>(null)
const envHost = ref<HTMLElement | null>(null)
const limitUpDownHost = ref<HTMLElement | null>(null)
const calendarHost = ref<HTMLElement | null>(null)
const sectionHosts: Record<SectionKey, Ref<HTMLElement | null>> = {
  overview: overviewHost,
  sentiment: sentimentHost,
  env: envHost,
  limitUpDown: limitUpDownHost,
  calendar: calendarHost,
}
const mountedSections = reactive<Record<SectionKey, boolean>>({
  overview: false,
  sentiment: false,
  env: false,
  limitUpDown: false,
  calendar: false,
})
const loadedSections = new Set<SectionKey>()
const queuedSections = new Set<SectionKey>()
let sectionObserver: IntersectionObserver | null = null
let sectionQueue: Promise<void> = Promise.resolve()

// ── 市场状态和定时器 ──
const statusError = ref('')
let refreshTimer: ReturnType<typeof setInterval> | null = null
const CACHE_TTL = 180000  // 交易时段自动刷新间隔（3 分钟，与后端缓存对齐）
// KeepAlive 页面激活标志：切走后置 false，阻止「激活期间发起、切走后落地」的加载流程重启定时器
let isActive = false
let activation = 0

async function checkMarketStatus(version: number) {
  try {
    const r = await getMarketStatus()
    if (version !== activation) return
    if (r.code !== 200 || !r.data) throw new Error(r.msg || '无法确认当前交易时段')
    statusError.value = ''
    return r.data
  } catch (e: any) {
    if (version === activation) statusError.value = `市场状态查询失败，自动刷新暂停。请手动刷新或等待下次检查（${e.message}）`
  }
}

function startAutoRefresh(version: number) {
  stopAutoRefresh()
  // 盘前、午休打开也能跨入交易时段。非交易时只检查状态。
  refreshTimer = setInterval(async () => {
    if (document.visibilityState === 'hidden') return
    const status = await checkMarketStatus(version)
    if (version !== activation || !status?.is_trading) return
    for (const key of loadedSections) queueSectionLoad(key, 'timer')
  }, CACHE_TTL)
}

function stopAutoRefresh() {
  if (refreshTimer) {
    clearInterval(refreshTimer)
    refreshTimer = null
  }
}

async function runSectionTask(key: SectionKey, refresh: boolean, version: number) {
  switch (key) {
    case 'overview':
      return overviewSection.value?.load(refresh)
    case 'sentiment':
      return sentimentSection.value?.load(refresh)
    case 'env':
      // 全市场 ADX 的有效期和归档日由后端判断，只有卡片内手动刷新清缓存。
      return envSection.value?.load(false)
    case 'limitUpDown': {
      const error = await limitSection.value?.load(refresh)
      if (version !== activation) return
      const sectorsError = await limitSection.value?.loadSectors(refresh)
      return error || sectorsError
    }
    case 'calendar':
      return calendarSection.value?.load()
  }
}

function queueSectionLoad(key: SectionKey, origin: 'initial' | 'timer' | 'return' = 'initial'): void {
  if (!isActive) return
  if (queuedSections.has(key)) return
  if (origin === 'initial' && loadedSections.has(key)) return

  const version = activation
  mountedSections[key] = true
  queuedSections.add(key)
  sectionQueue = sectionQueue.then(async () => {
    await nextTick()
    if (version !== activation || !isActive) return
    const title = SECTION_TASKS[key]
    const cardOpId = opStore.start(`加载${title}`, 'ui', 'market', title)
    try {
      const error = await runSectionTask(key, origin === 'timer', version)
      if (version !== activation) return opStore.complete(cardOpId, '已离开行情页')
      loadedSections.add(key)
      if (error) opStore.fail(cardOpId, error)
      else opStore.complete(cardOpId)
    } catch (e: any) {
      opStore.fail(cardOpId, e.message || `${title}加载失败`)
    }
  }).finally(() => {
    if (version === activation) queuedSections.delete(key)
  })
}

function observeSections(): void {
  sectionObserver?.disconnect()
  sectionObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue
      const key = (entry.target as HTMLElement).dataset.section as SectionKey | undefined
      if (key && key in SECTION_TASKS) queueSectionLoad(key)
    }
  }, { rootMargin: '300px 0px' })

  void nextTick(() => {
    for (const host of Object.values(sectionHosts)) {
      if (host.value) sectionObserver?.observe(host.value)
    }
  })
}

// KeepAlive 缓存行情页后，切回不触发 onMounted，数据停留在切走时。
// 行情页是实时数据页：切回时在 onActivated 重新拉取（涨跌停→连带刷新分时图），
// 保留 tab/页码等 UI 状态；首次挂载 KeepAlive 同样触发 activated，替代原 onMounted。
onActivated(async () => {
  isActive = true
  const version = ++activation
  // ── 操作状态栏 ──
  const opId = opStore.start('正在加载行情数据', 'ui')

  // ── 第一步：查询市场状态 ──
  await checkMarketStatus(version)
  if (!isActive || version !== activation) {
    opStore.complete(opId, '已离开行情页')
    return
  }

  // 只挂载并加载进入视口附近的区块；已加载区块在重新进入页面时串行刷新。
  observeSections()
  for (const key of loadedSections) queueSectionLoad(key, 'return')
  startAutoRefresh(version)
  opStore.complete(opId, '行情页已就绪，滚动时按区块加载')
})

function stopMarketPage() {
  isActive = false
  activation++
  queuedSections.clear()
  stopAutoRefresh()
  sectionObserver?.disconnect()
  sectionObserver = null
}
onDeactivated(stopMarketPage)
onUnmounted(stopMarketPage)
</script>

<template>
  <div class="market-page">
    <div v-if="statusError" class="status-error" role="alert">{{ statusError }}</div>
    <div class="page-note">
      大盘概览、市场情绪与涨跌停采用盘中 QMT 快照口径，交易时段每 3 分钟刷新。历史快照标注保存日期。
      「盘后复盘」汇总日终数据，「盘前晨报」呈现开盘前观察。
    </div>

    <!-- ── 内容区：区块进入视口附近后才挂载并串行加载 ── -->
    <div class="market-sections">
      <div ref="overviewHost" class="market-section-host" :class="{ 'host-overview': !mountedSections.overview }" data-section="overview">
        <OverviewSection v-if="mountedSections.overview" ref="overviewSection" />
        <div v-else class="section-placeholder" role="status">滚动到此处加载大盘概览</div>
      </div>
      <div ref="sentimentHost" class="market-section-host" :class="{ 'host-sentiment': !mountedSections.sentiment }" data-section="sentiment">
        <SentimentSection v-if="mountedSections.sentiment" ref="sentimentSection" />
        <div v-else class="section-placeholder" role="status">滚动到此处加载市场情绪</div>
      </div>
      <div ref="envHost" class="market-section-host" :class="{ 'host-env': !mountedSections.env }" data-section="env">
        <MarketEnvSection v-if="mountedSections.env" ref="envSection" />
        <div v-else class="section-placeholder" role="status">滚动到此处加载市场环境</div>
      </div>
      <div ref="limitUpDownHost" class="market-section-host" :class="{ 'host-limit': !mountedSections.limitUpDown }" data-section="limitUpDown">
        <LimitUpDownSection v-if="mountedSections.limitUpDown" ref="limitSection" />
        <div v-else class="section-placeholder" role="status">滚动到此处加载涨跌停全景</div>
      </div>
      <div ref="calendarHost" class="market-section-host" :class="{ 'host-calendar': !mountedSections.calendar }" data-section="calendar">
        <CalendarSection v-if="mountedSections.calendar" ref="calendarSection" />
        <div v-else class="section-placeholder" role="status">滚动到此处加载财经日历</div>
      </div>
      <MarketDataSection />
    </div>
  </div>
</template>

<style scoped>
.market-page {
  container-type: inline-size;
  font-variant-numeric: tabular-nums;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.status-error { color: var(--color-danger); }
.market-page :deep(.card-hd) { flex-wrap: wrap; font-size: var(--text-md); }
.market-page :deep(.hd-extra) {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px; max-width: 100%;
}
.market-page :deep(.card:hover) { box-shadow: none; }
@container (max-width: 520px) {
  .market-page :deep(.card-hd) { padding: 12px 10px 0; }
  .market-page :deep(.card-bd) { padding: 12px 10px; }
}

/* 口径说明条：三页时点不同（实时 / 日终 / 盘前），数字不同不是 bug */
.page-note {
  font-size: var(--text-sm);
  color: var(--color-text-secondary);
  line-height: 1.7;
  padding: 6px 10px;
  background: var(--color-surface);
  border-radius: var(--radius-sm);
}

.market-sections {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.market-section-host {
  min-height: 120px;
}

/* 预留接近真实卡片的占位高度，避免多个区块同时进入观察区而失去懒加载效果。 */
.host-overview { min-height: 560px; }
.host-sentiment { min-height: 460px; }
.host-env { min-height: 300px; }
.host-limit { min-height: 900px; }
.host-calendar { min-height: 640px; }

.section-placeholder {
  display: grid;
  min-height: inherit;
  place-items: center;
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface-alt);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
}

</style>
