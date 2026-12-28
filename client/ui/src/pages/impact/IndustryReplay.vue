<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter, type LocationQueryRaw } from 'vue-router'
import {
  loadIndustryReplay, loadIndustryReplayDay, loadIndustryReplayStatus, submitIndustryReplay,
  type IndustryRecipeKey, type IndustryReplayDay, type IndustryReplayReport, type IndustryReplayStatus, type IndustryStock,
} from '@/api/industryReplay'

const route = useRoute()
const router = useRouter()
const report = ref<IndustryReplayReport>()
const day = ref<IndustryReplayDay>()
const stock = ref<IndustryStock>()
const stockTitle = ref<HTMLElement>()
const replay = ref<IndustryReplayStatus>()
const loading = ref(true)
const readingDay = ref(false)
const submitting = ref(false)
const reportError = ref('')
const dayError = ref('')
const replayError = ref('')
let replayRequest = 0
let timer: ReturnType<typeof setTimeout> | undefined
let focusCode = ''
let disposed = false

function query(key: string): string {
  const value = route.query[key]
  return typeof value === 'string' ? value : ''
}

const segmentId = computed(() => query('segment') || report.value?.segments[0]?.label || '')
const segment = computed(() => report.value?.segments.find((item) => item.label === segmentId.value))
const signal = computed(() => query('signal_date') || segment.value?.signals[0] || '')
const holding = computed(() => query('holding_days') || '1')
const metric = computed(() => report.value?.summary.find((item) =>
  item.segment === segmentId.value && item.holding === Number(holding.value)))
const planned = computed(() => report.value?.segments.reduce((sum, item) => sum + item.signals.length, 0) ?? 0)
const running = computed(() => replay.value?.status === 'running' || replay.value?.status === 'busy')
const phaseNames: Record<string, string> = {
  reading_frozen: '正在读取冻结输入', rebuilding_industries: '正在复算行业榜',
  recomputing_returns: '正在重算选股与收益', verifying: '正在核对归档校验值',
}
const replayMessage = computed(() => {
  const state = replay.value
  if (state?.status === 'running') return phaseNames[state.phase || ''] || '复算任务已登记'
  if (state?.status === 'busy') return '另一份强势行业复验正在运行'
  if (state?.status === 'completed') return '复算一致 · ' + state.matched_days + ' 个信号日 · ' + state.matched_files + ' 项校验'
  if (state?.status === 'cancelled') return '复算已停止'
  if (state?.status === 'failed') return '复算失败'
  return ''
})

function errorText(error: unknown, heading: string): string {
  const result = error as { response?: { data?: { msg?: string } }; message?: string }
  return result?.response?.data?.msg || result?.message || heading
}

function quantity(value?: number | null, digits = 2): string {
  return value == null ? '—' : value.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}

function signed(value?: number | null, scale = 1, suffix = ''): string {
  return value == null ? '—' : (value > 0 ? '+' : '') + (value * scale).toFixed(3) + suffix
}

function recipe(key: IndustryRecipeKey) {
  return report.value?.recipes.find((item) => item.key === key)
}

function timestamp(value: string): string {
  return value.replace('T', ' ').slice(0, 19)
}

function selectionQuery(changes: LocationQueryRaw): LocationQueryRaw {
  return { ...route.query, run_id: report.value?.run_id, segment: segmentId.value, holding_days: holding.value,
    signal_date: signal.value, ...changes }
}

function change(key: 'segment' | 'holding_days' | 'signal_date', event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  const reset = key === 'segment' ? { signal_date: undefined, stock_code: undefined }
    : key === 'signal_date' ? { stock_code: undefined } : {}
  void router.push({ query: selectionQuery({ ...reset, [key]: value }) })
}

watch(() => query('run_id'), async (id, _previous, onCleanup) => {
  if (id && id === report.value?.run_id) return
  let current = true
  onCleanup(() => { current = false })
  report.value = undefined
  reportError.value = ''
  loading.value = true
  try {
    const response = await loadIndustryReplay(id || undefined)
    if (!current) return
    if (response.code !== 200) throw new Error(response.msg || '读取归档失败')
    if (response.data?.status === 'ready') report.value = response.data
  } catch (error) {
    if (current) reportError.value = errorText(error, '读取归档失败')
  } finally {
    if (current) loading.value = false
  }
}, { immediate: true })

watch([() => report.value?.run_id, segmentId, signal, holding, () => query('stock_code')],
  async ([id, sample, date, period, code], _previous, onCleanup) => {
    let current = true
    onCleanup(() => { current = false })
    stock.value = undefined
    dayError.value = ''
    readingDay.value = false
    if (!day.value || day.value.run_id !== id || day.value.signal_date !== date || day.value.holding_days !== Number(period)) {
      day.value = undefined
    }
    if (!id) return
    if (!segment.value?.signals.includes(date) || !report.value?.holding_days.includes(Number(period))) {
      dayError.value = '信号日或持有期不属于所选样本段，请重新选择'
      return
    }
    readingDay.value = true
    try {
      const response = await loadIndustryReplayDay(id, date, period, code || undefined)
      if (!current || sample !== segmentId.value) return
      if (response.code !== 200 || !response.data) throw new Error(response.msg || '读取逐日归档失败')
      day.value = response.data
      stock.value = response.data.stock
      if (code && code === focusCode && stock.value) {
        focusCode = ''
        await nextTick()
        if (current) stockTitle.value?.focus()
      }
    } catch (error) {
      if (current) dayError.value = errorText(error, '读取逐日归档失败')
    } finally {
      if (current) readingDay.value = false
    }
  }, { immediate: true })

async function refreshReplay(id: string, ticket: number): Promise<void> {
  try {
    const response = await loadIndustryReplayStatus(id)
    if (ticket !== replayRequest) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '读取复算进度失败')
    replay.value = response.data
    replayError.value = ''
    if (running.value) timer = setTimeout(() => void refreshReplay(id, ticket), 1500)
  } catch (error) {
    if (ticket === replayRequest) replayError.value = errorText(error, '读取复算进度失败')
  }
}

watch([() => report.value?.run_id, () => route.fullPath], ([id, _path], previous) => {
  clearTimeout(timer)
  const ticket = ++replayRequest
  if (id !== previous?.[0]) replay.value = undefined
  if (id) void refreshReplay(id, ticket)
}, { immediate: true })

async function rerun(): Promise<void> {
  const id = report.value?.run_id
  if (!id || running.value || submitting.value) return
  submitting.value = true
  replayError.value = ''
  try {
    const response = await submitIndustryReplay(id)
    if (response.code !== 200 || !response.data ||
        (!response.data.triggered && !response.data.reused && response.data.reason !== 'running')) {
      throw new Error(response.msg || '提交复算失败')
    }
    if (!disposed && report.value?.run_id === id) {
      clearTimeout(timer)
      await refreshReplay(id, ++replayRequest)
    }
  } catch (error) {
    replayError.value = errorText(error, '提交复算失败')
  } finally {
    submitting.value = false
  }
}

onBeforeUnmount(() => {
  disposed = true
  replayRequest += 1
  clearTimeout(timer)
})
</script>

<template>
  <div class="industry-replay">
    <p v-if="loading" role="status" class="context">正在读取强势行业复验归档…</p>
    <p v-else-if="reportError" role="alert" class="error">{{ reportError }}</p>
    <p v-else-if="!report" class="context">暂无强势行业复验归档</p>
    <template v-else>
      <section class="panel" aria-labelledby="industry-replay-title">
        <div class="heading">
          <div>
            <h2 id="industry-replay-title">强势行业复验</h2>
            <p class="context">申万二级历史重建 · {{ report.segments.length }} 个样本段 · {{ planned }} 个信号日</p>
          </div>
          <button type="button" :disabled="running || submitting" @click="rerun">
            {{ submitting ? '提交中…' : '重跑冻结输入' }}
          </button>
        </div>
        <div v-if="replayMessage || replayError" class="replay-status">
          <p role="status" :class="{ error: replay?.status === 'failed' }">{{ replayMessage }}<span v-if="replay?.progress">
            · {{ replay.progress.processed }}／{{ replay.progress.total }}</span></p>
          <progress v-if="replay?.status === 'running' && replay.progress"
                    aria-label="当前复算阶段进度" :value="replay.progress.processed" :max="replay.progress.total"></progress>
          <p v-if="replayError || replay?.reason" role="alert" class="error">{{ replayError || replay?.reason }}</p>
        </div>
        <div class="filters">
          <label>样本段
            <select name="industry_segment" :value="segmentId" @change="change('segment', $event)">
              <option v-for="(item, index) in report.segments" :key="item.label" :value="item.label">
                第 {{ index + 1 }} 段 · {{ item.start }} 至 {{ item.last }}
              </option>
            </select>
          </label>
          <label>持有期
            <select name="industry_holding" :value="holding" @change="change('holding_days', $event)">
              <option v-for="period in report.holding_days" :key="period" :value="period">{{ period }} 日</option>
            </select>
          </label>
        </div>
        <p v-if="segment" class="context">收益窗口 {{ segment.entry }} 至 {{ segment.exit }} · 开盘至开盘，费前</p>
        <div v-if="metric" class="table-window" tabindex="0" role="region" aria-label="样本段超额比较">
          <table>
            <thead><tr><th scope="col">组合</th><th scope="col">有效／计划信号日</th><th scope="col">平均同池超额（百分点）</th></tr></thead>
            <tbody>
              <tr v-for="item in report.recipes" :key="item.key">
                <th scope="row">{{ item.name }}</th><td>{{ metric.valid }}／{{ metric.planned }}</td>
                <td>{{ signed(item.key === 'ten' ? metric.ten_pp : metric.two_pp) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="context">所选样本段及持有期暂无汇总</p>
        <details class="context version">
          <summary>归档版本</summary>
          <p>归档编号 <code>{{ report.run_id }}</code></p>
          <p>冻结输入 <code>{{ report.input_version }}</code></p>
          <p>{{ report.price_start }} 至 {{ report.price_end }} · {{ report.formula_version }}</p>
        </details>
      </section>

      <section v-if="segment" class="panel" aria-labelledby="industry-replay-day">
        <div class="heading">
          <h2 id="industry-replay-day">信号日 Top 5</h2>
          <label>信号日
            <select name="industry_signal" :value="signal" @change="change('signal_date', $event)">
              <option v-for="date in segment.signals" :key="date" :value="date">{{ date }}</option>
            </select>
          </label>
        </div>
        <p v-if="readingDay" role="status" class="context">正在读取逐日证据…</p>
        <p v-if="dayError" role="alert" class="error">{{ dayError }}</p>
        <template v-if="day">
          <p class="context">强势行业 {{ day.industries.map((item) => item.name).join('、') }} · 开盘收益 {{ day.dates[0] }} 至 {{ day.dates[1] }}</p>
          <p class="context">共同候选池有效收益 {{ day.labeled }}／{{ day.common_pool }} · 同池等权 {{ signed(day.benchmark, 100, '%') }}</p>
          <p v-if="!day.valid" class="notice">当日不可比较<span v-if="day.status_unknown.length"> · 证券状态缺证</span><span v-else> · 收益标签或名单覆盖不足</span></p>
          <div class="top-grid" v-if="day.portfolios.length">
            <section v-for="item in day.portfolios" :key="item.key" class="portfolio">
              <h3>{{ recipe(item.key)?.name }}</h3>
              <p class="context">Top 5 均值 {{ signed(item.mean, 100, '%') }} · 同池超额 {{ signed(item.excess, 100) }}<span v-if="item.excess != null"> 个百分点</span></p>
              <div v-if="item.picks.length" class="table-window" tabindex="0" role="region" :aria-label="recipe(item.key)?.name + ' Top 5'">
                <table>
                  <thead><tr><th scope="col">排名与证券</th><th scope="col">行业</th><th scope="col">综合分</th><th scope="col">开盘收益</th></tr></thead>
                  <tbody>
                    <tr v-for="pick in item.picks" :key="pick.code">
                      <th scope="row">{{ pick.rank }}
                        <RouterLink :to="{ query: selectionQuery({ stock_code: pick.code }) }" :data-stock="pick.code"
                                    @click="focusCode = pick.code">{{ pick.code }}</RouterLink>
                      </th>
                      <td>{{ pick.industry }}</td><td>{{ quantity(pick.score, 4) }}</td><td>{{ signed(pick.return, 100, '%') }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p v-else class="context">完整因子候选不足 5 只</p>
            </section>
          </div>
        </template>
      </section>

      <section v-if="stock" class="panel" aria-labelledby="industry-stock-proof">
        <h2 id="industry-stock-proof" ref="stockTitle" tabindex="-1">{{ stock.code }} 逐股证据</h2>
        <p class="context">{{ stock.membership.name }} · 计入 {{ timestamp(stock.membership.effective_at) }}
          · 更新 {{ timestamp(stock.membership.updated_at) }}</p>
        <p class="context">信号日状态正常 · {{ stock.security.source }}
          <template v-if="stock.security.listed_on"> · 上市 {{ stock.security.listed_on }}</template>
          · 首根原始日线 {{ stock.security.first_bar }}</p>
        <p class="label-line">
          <template v-if="stock.label.adjusted_opens">
            {{ stock.label.dates[0] }} 开盘 {{ quantity(stock.label.adjusted_opens[0], 4) }} 元
            · {{ stock.label.dates[1] }} 开盘 {{ quantity(stock.label.adjusted_opens[1], 4) }} 元
            · 前复权基准 {{ stock.label.basis_date }} · {{ signed(stock.label.return, 100, '%') }}
          </template>
          <template v-else>{{ stock.label.dates[0] }} 至 {{ stock.label.dates[1] }} ·
            {{ stock.label.status === 'zero_volume' ? '零成交或停牌' : '开盘价缺失或无效' }}</template>
        </p>
        <p class="context">原始开盘 {{ quantity(stock.label.raw_opens[0], 4) }}／{{ quantity(stock.label.raw_opens[1], 4) }} 元</p>
        <details v-for="position in stock.positions" :key="position.key">
          <summary>{{ recipe(position.key)?.name }} · 第 {{ position.rank }} 名 · 综合分 {{ quantity(position.score, 4) }}</summary>
          <dl class="raw-factors">
            <div v-for="factor in recipe(position.key)?.factors" :key="factor.key">
              <dt :title="factor.formula">{{ factor.name }}</dt>
              <dd>{{ factor.unit === 'ratio' ? signed(position.raw[factor.key], 100, '%') : quantity(position.raw[factor.key], 6) }}</dd>
            </div>
          </dl>
        </details>
        <details v-if="stock.prices.length">
          <summary>冻结价格窗 · {{ stock.prices.length }} 根</summary>
          <div class="table-window prices" tabindex="0" role="region" aria-label="冻结日线">
            <table>
              <thead><tr><th scope="col">交易日</th><th scope="col">原收盘</th><th scope="col">复权收盘</th><th scope="col">成交股数</th><th scope="col">成交额（元）</th></tr></thead>
              <tbody>
                <tr v-for="bar in stock.prices" :key="bar.date">
                  <th scope="row">{{ bar.date }}</th><td>{{ quantity(bar.close_raw, 4) }}</td><td>{{ quantity(bar.close_adjusted, 4) }}</td>
                  <td>{{ quantity(bar.volume, 0) }}</td><td>{{ quantity(bar.amount) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
      </section>
    </template>
  </div>
</template>

<style scoped>
.industry-replay { display: grid; gap: 16px; min-inline-size: 0; }
.panel { min-inline-size: 0; padding: 16px; border: 1px solid var(--color-border); border-radius: 8px; background: var(--color-surface); }
.heading, .filters { display: flex; flex-wrap: wrap; align-items: end; gap: 12px; }
.heading { align-items: center; justify-content: space-between; margin-block-end: 12px; }
.filters { margin-block: 12px; }
h2, h3, p, dl, dd { margin: 0; }
h2 { font-size: 16px; }
h3 { font-size: 14px; }
.context, .replay-status { color: var(--color-text-secondary); font-size: 12px; margin-block: 5px; }
.error { color: var(--color-danger); }
.notice { color: var(--color-warning); margin-block: 8px; }
.version { overflow-wrap: anywhere; }
.label-line { margin-block: 10px; }
label { display: grid; gap: 4px; color: var(--color-text-secondary); font-size: 12px; max-inline-size: 100%; }
button, select { min-block-size: 36px; max-inline-size: 100%; padding: 6px 10px; border: 1px solid var(--color-border); border-radius: 5px; background: var(--color-surface-alt); color: var(--color-text); font: inherit; }
button, summary { cursor: pointer; }
button:disabled { opacity: .65; cursor: wait; }
progress { inline-size: min(100%, 220px); accent-color: var(--color-primary); }
.top-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 385px), 1fr)); gap: 18px; margin-block-start: 16px; }
.portfolio { min-inline-size: 0; }
.table-window { max-inline-size: 100%; overflow: auto; margin-block: 8px; }
.prices { max-block-size: 18rem; }
.prices thead { position: sticky; inset-block-start: 0; background: var(--color-surface); }
table { inline-size: 100%; border-collapse: collapse; text-align: end; white-space: nowrap; font-variant-numeric: tabular-nums; }
th, td { padding: 8px; border-block-end: 1px solid var(--color-border); font-weight: 400; }
thead th { font-size: 12px; color: var(--color-text-secondary); }
th:first-child { text-align: start; }
a { color: var(--color-primary); text-underline-offset: 3px; }
details { margin-block-start: 8px; }
.raw-factors { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 160px), 1fr)); gap: 8px; margin-block: 8px; }
.raw-factors dt { color: var(--color-text-secondary); font-size: 12px; }
</style>
