<script setup lang="ts">
defineOptions({ name: 'CalendarSection' })
/**
 * 财经日历 — 未来 7 天经济事件列表（MarketPage 子区块，§18 / 14-SPEC）
 * 从 /market/calendar 读取事件，手动采集统一进入数据中心，
 * 向父页面暴露 load() 由页面统一编排加载。
 */
import { ref, computed } from 'vue'
import { useRouter } from 'vue-router'
import { getCalendarEvents } from '@/api/market'
import { sectionData, useMarketSection } from './useMarketSection'
import Card from '@/components/common/Card.vue'
import SectionState from '@/components/common/SectionState.vue'
import type { CalendarEvent } from '@/types'

const router = useRouter()

// ── 财经日历（§18） ──
const calendarEvents = ref<CalendarEvent[]>([])
const calendarDays = 7
const calendarFilter = ref<'all' | 'important'>('all')

const filteredCalendarEvents = computed(() =>
  calendarFilter.value === 'important'
    ? calendarEvents.value.filter(e => e.importance >= 2)
    : calendarEvents.value
)

const calendarExpanded = ref<string | null>(null)

function calendarKey(ev: CalendarEvent): string {
  return [ev.event_date, ev.event_time, ev.country, ev.title].join('|')
}

function toggleCalendar(ev: CalendarEvent): void {
  const key = calendarKey(ev)
  calendarExpanded.value = calendarExpanded.value === key ? null : key
}

function fmtVal(v: string | null | undefined): string {
  return v ? v : '--'
}

const CATEGORY_LABELS: Record<string, string> = {
  interest_rate: '利率', inflation: '通胀', employment: '就业', pmi: 'PMI',
  gdp: 'GDP', trade: '贸易', monetary: '货币', housing: '房产',
  retail: '零售', industry: '工业', other: '其他',
}

function categoryLabel(cat: string): string {
  return CATEGORY_LABELS[cat] || cat
}

function importanceText(imp: number): string {
  if (imp >= 3) return '高'
  if (imp >= 2) return '中'
  return '低'
}

const { loading, loadError, load, refresh } = useMarketSection('财经日历', async () => {
  calendarEvents.value = sectionData(await getCalendarEvents(calendarDays)) ?? []
})

defineExpose({ load, refresh })

/** 空态文案（P2-5 三态统一，含采集引导） */
const calendarEmptyText = computed(() =>
  `暂无财经日历数据，点击"去采集"获取未来 ${calendarDays} 天重要经济事件`)
</script>

<template>
  <!-- ── 财经日历（§18） ── -->
  <Card title="财经日历" class="calendar-card">
    <template #extra>
      <span v-if="calendarEvents.length" class="sentiment-ts">未来 {{ calendarDays }} 天</span>
      <button class="btn-text" @click="router.push('/data-center?dataset=calendar')">去采集</button>
      <button class="card-refresh-btn" @click="refresh" :disabled="loading">
        <span v-if="loading">刷新中</span>
        <span v-else>刷新</span>
      </button>
    </template>

    <!-- 三态统一（P2-5） -->
    <SectionState
      :error="loadError"
      :loading="loading"
      :empty="calendarEvents.length === 0"
      :empty-text="calendarEmptyText"
      loading-text="加载财经日历..."
    >
      <!-- 筛选 tabs -->
      <div class="limit-tabs">
        <button class="tab-btn" :class="{ active: calendarFilter === 'all' }" @click="calendarFilter = 'all'">
          全部 <span class="tab-count">{{ calendarEvents.length }}</span>
        </button>
        <button class="tab-btn" :class="{ active: calendarFilter === 'important' }" @click="calendarFilter = 'important'">
          重要 <span class="tab-count">{{ calendarEvents.filter(e => e.importance >= 2).length }}</span>
        </button>
      </div>

      <!-- 事件列表 -->
      <div v-if="!filteredCalendarEvents.length" class="section-empty" role="status">未来 7 天没有符合筛选条件的事件</div>
      <div v-else class="calendar-list">
        <button v-for="ev in filteredCalendarEvents" :key="calendarKey(ev)" type="button" class="cal-item"
                :aria-expanded="calendarExpanded === calendarKey(ev)" @click="toggleCalendar(ev)">
          <span class="cal-date">{{ ev.event_date.slice(5) }}<span v-if="ev.event_time" class="cal-time">{{ ev.event_time }}</span></span>
          <span class="cal-country">{{ ev.country }}</span>
          <span class="cal-title">{{ ev.title }}</span>
          <span class="type-tag" :class="'cal-' + ev.category">{{ categoryLabel(ev.category) }}</span>
          <span class="cal-imp" :class="'imp-' + ev.importance">{{ importanceText(ev.importance) }}</span>
          <span v-if="calendarExpanded === calendarKey(ev)" class="cal-detail">
            <span class="cal-detail-item">预期 <b>{{ fmtVal(ev.forecast_value) }}</b></span>
            <span class="cal-detail-item">前值 <b>{{ fmtVal(ev.previous_value) }}</b></span>
            <span class="cal-detail-item">实际 <b>{{ fmtVal(ev.actual_value) }}</b></span>
          </span>
        </button>
      </div>
    </SectionState>
  </Card>
</template>

<style scoped>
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

/* ── Tab 切换栏（与涨跌停卡片共用样式） ── */
.limit-tabs {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--color-border);
  padding-bottom: 0;
}

.tab-btn {
  padding: 6px 14px;
  border: none;
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  transition: all 0.15s;
  white-space: nowrap;
}

.tab-btn:hover {
  color: var(--color-text);
}

.tab-btn.active {
  color: var(--color-primary);
  border-bottom-color: var(--color-primary);
  font-weight: 600;
}

.tab-count {
  font-weight: 400;
  font-size: 11px;
  opacity: 0.7;
  margin-left: 2px;
}

/* ── 财经日历卡片 ── */
.calendar-card { font-size: 13px; }
.calendar-list { display: flex; flex-direction: column; gap: 4px; margin-top: 8px; max-height: 320px; overflow-y: auto; }
.cal-item { border: 0; background: transparent; font: inherit; text-align: left; color: inherit; display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 6px 8px; border-radius: var(--radius-md); transition: background 0.1s; cursor: pointer; }
.cal-item:hover { background: var(--color-hover); }
.cal-detail { flex-basis: 100%; display: flex; flex-wrap: wrap; gap: 6px 16px; padding: 6px 10px; background: var(--color-bg); border-radius: var(--radius-sm); font-size: 12px; color: var(--color-text-secondary); }
.cal-detail-item b { color: var(--color-text); font-family: monospace; font-weight: 600; }
.cal-date { font-family: monospace; font-size: 12px; color: var(--color-text-secondary); width: 86px; white-space: nowrap; flex-shrink: 0; }
.cal-time { color: var(--color-text-secondary); margin-left: 4px; }
.cal-country { width: 40px; text-align: center; color: var(--color-text-secondary); font-size: 12px; flex-shrink: 0; }
.cal-title { flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cal-imp { font-size: 12px; font-weight: 600; width: 24px; text-align: center; flex-shrink: 0; }
.cal-imp.imp-3 { color: var(--color-danger); }
.cal-imp.imp-2 { color: var(--color-warning); }
.cal-imp.imp-1 { color: var(--color-text-secondary); }
.cal-item[aria-expanded="true"] .cal-title { white-space: normal; overflow-wrap: anywhere; }
@container (max-width: 600px) {
  .cal-item { padding: 9px 0; row-gap: 4px; border-bottom: 1px solid var(--color-border); }
  .cal-title { flex-basis: 100%; order: 1; white-space: normal; overflow-wrap: anywhere; }
  .cal-detail { order: 2; }
  .cal-country { width: auto; margin-right: auto; }
}

.type-tag {
  display: inline-block;
  padding: 1px 5px;
  border-radius: 3px;
  font-size: 10px;
  line-height: 1.4;
}
.type-tag.cal-interest_rate { background: rgba(52,152,219,0.12); color: #2980b9; }
.type-tag.cal-inflation { background: rgba(231,76,60,0.12); color: #c0392b; }
.type-tag.cal-employment { background: rgba(39,174,96,0.12); color: #27ae60; }
.type-tag.cal-pmi { background: rgba(155,89,182,0.12); color: #8e44ad; }
.type-tag.cal-gdp { background: rgba(230,126,34,0.12); color: #d35400; }
.type-tag.cal-trade { background: rgba(52,73,94,0.12); color: #34495e; }
.type-tag.cal-monetary { background: rgba(22,160,133,0.12); color: #16a085; }
.type-tag.cal-other { background: rgba(149,165,166,0.12); color: #7f8c8d; }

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
