<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { getNewsWatchCoverage, type NewsWatchCoverage } from '@/api/dataCenter'
import type { CollectionScope } from '@/types'

const props = defineProps<{ selection: { day: string; today: string }; disabled: boolean; revision: number }>()
const emit = defineEmits<{ start: [scope?: CollectionScope] }>()
const kind = ref<'articles' | 'watch'>('articles')
const target = ref<'market' | 'stock'>('market')
const period = ref<'dates' | 'recent'>('dates')
const stock = ref('')
const stockTouched = ref(false)
const start = ref('')
const end = ref('')
const tradeDay = ref('')
const coverage = ref<NewsWatchCoverage>()
const reading = ref(false)
const failed = ref(false)
const retry = ref(0)
const kindInput = ref<HTMLSelectElement>()
const dated = computed(() => kind.value === 'articles' && period.value === 'dates')
const today = computed(() => props.selection.today)
const stockValid = computed(() => /^\d{6}(\.(SH|SZ|BJ))?$/i.test(stock.value))
const error = computed(() => {
  if (kind.value === 'articles' && target.value === 'stock' && stockTouched.value && !stockValid.value)
    return '请输入六位 A 股代码，可带 SH、SZ 或 BJ 后缀。'
  const days = dated.value ? [start.value, end.value] : kind.value === 'watch' ? [tradeDay.value] : []
  if (today.value && days.some(day => day > today.value)) return '补采日期不能晚于北京时间今天。'
  if (dated.value && start.value && end.value && start.value > end.value) return '开始日期不能晚于结束日期。'
  return ''
})
const validDay = (day: string) => /^\d{4}-\d{2}-\d{2}$/.test(day) && (!today.value || day <= today.value)
const ready = computed(() => {
  if (props.disabled) return false
  if (kind.value === 'watch') return validDay(tradeDay.value) && coverage.value?.trade_date === tradeDay.value
    && coverage.value.can_backfill && !reading.value
  if (target.value === 'stock' && !stockValid.value) return false
  return !dated.value || (validDay(start.value) && validDay(end.value) && start.value <= end.value)
})

watch(() => props.selection, ({ day }) => { start.value = end.value = tradeDay.value = day }, { immediate: true })
watch([kind, tradeDay, today, () => props.revision, retry], async (_next, _old, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  coverage.value = undefined
  reading.value = failed.value = false
  if (kind.value !== 'watch' || !validDay(tradeDay.value)) return
  const day = tradeDay.value
  reading.value = true
  try {
    const result = await getNewsWatchCoverage(day)
    if (result.code !== 200 || result.data?.trade_date !== day) throw new Error('缺口查询未完成')
    if (current) coverage.value = result.data
  } catch {
    if (current) failed.value = true
  } finally {
    if (current) reading.value = false
  }
}, { immediate: true })

function submit(): void {
  if (!ready.value) return
  if (kind.value === 'watch') {
    emit('start', { news_kind: 'watch', trade_date: tradeDay.value })
  } else if (dated.value) {
    emit('start', { news_kind: 'articles', start_date: start.value, end_date: end.value,
      ...(target.value === 'stock' ? { stock_code: stock.value } : {}) })
  } else {
    emit('start', target.value === 'stock' ? { stock_code: stock.value } : undefined)
  }
}

onMounted(() => kindInput.value?.focus())
</script>

<template>
  <form aria-label="新闻补采范围" :aria-describedby="error ? 'news-selection-error' : undefined" class="news-backfill" @submit.prevent="submit">
    <div class="fields">
      <label>补采内容
        <select ref="kindInput" v-model="kind" name="news_kind">
          <option value="articles">个股文章</option>
          <option value="watch">持仓和自选快讯</option>
        </select>
      </label>
      <template v-if="kind === 'articles'">
        <label>股票范围
          <select v-model="target" name="target">
            <option value="market">全市场 A 股</option><option value="stock">单只股票</option>
          </select>
        </label>
        <label v-if="target === 'stock'">A 股代码
          <input v-model.trim="stock" name="stock_code" placeholder="例如 600519.SH" maxlength="9"
                 pattern="[0-9]{6}([.]([Ss][Hh]|[Ss][Zz]|[Bb][Jj]))?" spellcheck="false" required
                 :aria-invalid="stockTouched && !stockValid || undefined" @blur="stockTouched = true">
        </label>
        <label>文章时间
          <select v-model="period" name="period">
            <option value="dates">指定发布日期</option><option value="recent">近期文章</option>
          </select>
        </label>
        <template v-if="dated">
          <label>开始日期<input v-model="start" type="date" name="start_date" :max="today || undefined" required></label>
          <label>结束日期<input v-model="end" type="date" name="end_date" :min="start || undefined"
                           :max="today || undefined" required></label>
        </template>
      </template>
      <label v-else>快讯日期<input v-model="tradeDay" name="trade_date" type="date" :max="today || undefined" required></label>
    </div>
    <p v-if="error" id="news-selection-error" role="alert">{{ error }}</p>
    <p v-if="kind === 'articles'">{{ target === 'market'
      ? '逐只搜索沪深北 A 股，收录标题匹配股票名称或代码的文章。同一批次可停止后续跑。'
      : '按这只股票的名称或代码搜索，收录标题匹配的文章。' }}</p>
    <template v-if="kind === 'watch'">
      <p>按所选日期归档的持仓和自选股，补扫带有对应证券标签的东财快讯。</p>
      <p v-if="reading" role="status">正在读取当日快讯缺口…</p>
      <p v-else-if="failed" role="alert">无法读取当日快讯缺口。<button type="button" @click="retry++">重试</button></p>
      <div v-else-if="coverage" class="coverage" aria-live="polite">
        <p v-if="coverage.cutoff">最后记录时点 {{ coverage.cutoff.slice(11, 16) }}<template v-if="coverage.watch_count != null"> · 当时关注 {{ coverage.watch_count }} 只</template></p>
        <p>可补 {{ coverage.pending_windows }} 段 · 范围未核实 {{ coverage.unverified_windows }} 段</p>
        <p v-if="coverage.tail_missing">缺少 16:00 收尾记录。</p>
        <p v-if="coverage.reason">{{ coverage.reason }}</p>
      </div>
    </template>
    <button class="submit" type="submit" :disabled="!ready">{{ kind === 'watch' ? '补采当日快讯缺口'
      : target === 'stock' ? '补采所选股票文章' : '补采全市场文章' }}</button>
  </form>
</template>

<style scoped>
.news-backfill { display: grid; gap: var(--space-2); padding-block: var(--space-3); border-bottom: 1px solid var(--color-border-light); }
.fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr)); gap: var(--space-2); }
label { display: grid; gap: var(--space-1); color: var(--color-text-secondary); font-size: var(--text-sm); }
select, input { min-width: 0; width: 100%; min-height: 38px; padding: var(--space-1) var(--space-2); color: var(--color-text); background: var(--color-surface); border: 1px solid var(--color-text-muted); border-radius: var(--radius-md); font: inherit; }
input:user-invalid { border-color: var(--color-danger); }
p { margin: 0; font-size: var(--text-sm); color: var(--color-text-secondary); }
p[role='alert'] { color: var(--color-danger); }
.coverage { display: grid; gap: var(--space-1); }
button { cursor: pointer; font: inherit; color: var(--color-primary-hover); }
.submit { justify-self: start; min-height: 36px; padding-inline: var(--space-3); background: var(--color-primary-bg); border: 1px solid var(--color-primary-hover); border-radius: var(--radius-md); }
.submit:disabled { opacity: .55; cursor: default; }
@media (pointer: coarse) { select, input, .submit { min-height: 48px; } }
</style>
