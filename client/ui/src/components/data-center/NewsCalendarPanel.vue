<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { getNewsCalendar } from '@/api/dataCenter'
import type { NewsCalendar, NewsCalendarDay } from '@/types'

const props = defineProps<{ revision: number }>()
const emit = defineEmits<{ selectDay: [day: string, today: string] }>()
const weekdays = ['一', '二', '三', '四', '五', '六', '日']
const integer = new Intl.NumberFormat('zh-CN')
const calendar = ref<NewsCalendar>()
const month = ref<string>()
const selectedDate = ref('')
const loading = ref(false)
const failed = ref(false)
const selected = computed(() => calendar.value?.days.find(day => day.date === selectedDate.value))
const monthLabel = computed(() => {
  const [year, number] = calendar.value?.month.split('-') ?? []
  return year ? `${year} 年 ${Number(number)} 月` : ''
})
const firstWeekday = computed(() => calendar.value
  ? (new Date(`${calendar.value.month}-01T00:00:00Z`).getUTCDay() + 6) % 7 : 0)
let request = 0

function dayStatus(day: NewsCalendarDay): string {
  if (day.article_count === null) return '未来'
  return day.article_count > 0 ? `已收录 ${integer.format(day.article_count)} 篇` : '未收录'
}

async function load(): Promise<void> {
  const current = ++request
  loading.value = true
  failed.value = false
  try {
    const response = await getNewsCalendar(month.value)
    if (current !== request) return
    const next = response.data
    if (response.code !== 200 || !next) throw new Error('新闻月历未返回')
    calendar.value = next
    const days = next.days ?? []
    if (!days.some(day => day.date === selectedDate.value)) {
      selectedDate.value = days.find(day => day.date === next.today)?.date
        ?? days.find(day => (day.article_count ?? 0) > 0)?.date
        ?? days.find(day => day.article_count !== null)?.date ?? ''
    }
  } catch {
    if (current === request) failed.value = true
  } finally {
    if (current === request) loading.value = false
  }
}

function moveMonth(offset: number): void {
  if (!calendar.value) return
  const target = new Date(`${calendar.value.month}-01T00:00:00Z`)
  target.setUTCMonth(target.getUTCMonth() + offset)
  month.value = target.toISOString().slice(0, 7)
}

function selectDay(day: string): void {
  if (day === selectedDate.value) emit('selectDay', day, calendar.value?.today ?? '')
  else selectedDate.value = day
}

watch([month, () => props.revision], () => void load(), { immediate: true })
watch([selectedDate, () => calendar.value?.today], ([day, today]) => emit('selectDay', day, today ?? ''))
</script>

<template>
  <section class="news-calendar" aria-label="个股新闻月历" :aria-busy="loading">
    <div class="month-heading">
      <h3>个股新闻月历</h3>
      <div v-if="calendar" class="month-controls" aria-label="新闻月历换月">
        <button type="button" :disabled="loading" @click="moveMonth(-1)">上月</button>
        <span class="month-label">{{ monthLabel }}</span>
        <button type="button" :disabled="loading || calendar.month >= calendar.today.slice(0, 7)"
                @click="moveMonth(1)">下月</button>
      </div>
    </div>
    <p class="calendar-note">含周末。数字是当天收录篇数；过往日期没有数字，表示本库未收录。</p>
    <p v-if="loading && !calendar" class="calendar-note" role="status">正在读取新闻月历…</p>
    <div v-else-if="failed" class="calendar-error">
      <p role="alert">无法读取该月新闻。</p>
      <button type="button" @click="load">重试</button>
    </div>
    <template v-else-if="calendar">
      <div class="weekdays" aria-hidden="true"><span v-for="day in weekdays" :key="day">{{ day }}</span></div>
      <div class="day-grid">
        <span v-for="blank in firstWeekday" :key="`blank-${blank}`" aria-hidden="true"></span>
        <button v-for="day in calendar.days ?? []" :key="day.date" type="button"
                :class="{ recorded: (day.article_count ?? 0) > 0 }"
                :disabled="day.article_count === null" :aria-pressed="day.date === selectedDate"
                :aria-current="day.date === calendar.today ? 'date' : undefined"
                :aria-label="`${day.date}，${dayStatus(day)}`" @click="selectDay(day.date)">
          <span>{{ Number(day.date.slice(-2)) }}</span>
          <small v-if="day.date === calendar.today" class="today">今天</small>
          <small v-if="day.article_count !== null && day.article_count > 0">{{ integer.format(day.article_count) }}</small>
        </button>
      </div>
      <dl v-if="selected && selected.article_count !== null" class="day-detail" aria-live="polite">
        <div><dt>发布日期</dt><dd>{{ selected.date }}</dd></div>
        <div><dt>收录文章</dt><dd>{{ integer.format(selected.article_count) }} 篇</dd></div>
        <div><dt>关联标的</dt><dd>{{ integer.format(selected.stock_count ?? 0) }} 只</dd></div>
      </dl>
    </template>
  </section>
</template>

<style scoped>
.news-calendar { padding-bottom: var(--space-4); margin-bottom: var(--space-4); border-bottom: 1px solid var(--color-border-light); }
.month-heading, .month-controls, .calendar-error { display: flex; align-items: center; flex-wrap: wrap; gap: var(--space-2); }
.month-heading { justify-content: space-between; }
h3 { font-size: var(--text-lg); }
.month-controls button, .calendar-error button {
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-surface);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}
.month-label, .day-detail dd { font-variant-numeric: tabular-nums; }
.month-label, .calendar-note, .calendar-error { font-size: var(--text-sm); }
.calendar-note { color: var(--color-text-secondary); margin-block: var(--space-2); }
.calendar-error { color: var(--color-danger); }
.weekdays, .day-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: var(--space-1); }
.weekdays { text-align: center; color: var(--color-text-secondary); font-size: var(--text-sm); margin-block: var(--space-2); }
.day-grid button {
  min-width: 0;
  min-height: 44px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-sm);
  background: var(--color-surface);
  color: var(--color-text);
  font-variant-numeric: tabular-nums;
}
.day-grid button.recorded { background: var(--color-down-bg); }
.day-grid button[aria-pressed="true"] { border-color: var(--color-primary); }
.day-grid button:disabled { color: var(--color-text-muted); background: var(--color-surface-hover); }
.day-grid button:not(:disabled):hover, .month-controls button:not(:disabled):hover { border-color: var(--color-primary); }
button:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 1px; }
button:disabled { cursor: default; }
.day-grid small { max-width: 100%; overflow: hidden; text-overflow: ellipsis; font-size: var(--text-xs); }
.today { color: var(--color-primary); }
.day-detail { display: flex; flex-wrap: wrap; gap: var(--space-2) var(--space-5); margin-top: var(--space-3); }
.day-detail dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
.day-detail dd { font-weight: 600; }
</style>
