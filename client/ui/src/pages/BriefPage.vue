<script setup lang="ts">
import { computed, onActivated, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { getBriefReport, getBriefReportDates } from '@/api/brief'
import type { BriefReport, ReportMetric } from '@/api/brief'

defineOptions({ name: 'BriefPage' })
const props = defineProps<{ reportDate?: string }>()

const brief = ref<BriefReport | null>(null)
const dates = ref<string[]>([])
const trading = ref<boolean | null>(null)
const today = ref('')
const date = ref(props.reportDate ?? '')
const loading = ref(false)
const errMsg = ref('')
const dateError = ref('')
let requestId = 0

const market = computed(() => brief.value?.market)
const rotation = computed(() => brief.value?.rotation)
const breadthByDay = computed(() => market.value?.breadth ?? [])
const breadth = computed(() => breadthByDay.value.slice(-1)[0])
const picks = computed(() => brief.value?.picks?.picks ?? [])
const integer = new Intl.NumberFormat('zh-CN')
const decimal = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const boardGroups = { industry: '行业', concept: '重点概念' } as const
const boardGroupKeys = ['industry', 'concept'] as const

const reasons: Record<string, string> = {
  read_failed: '行情读取失败',
  missing_dates: '缺少所需交易日行情',
  missing_previous: '缺少前收对比日行情',
  missing_baseline: '缺少日 K 覆盖基数',
  calendar_unverified: '交易日历覆盖不足',
  insufficient_coverage: '日 K 覆盖不足',
  price_unverified: '价格基准待核验',
  low_coverage: '可比样本不足',
  insufficient_sample: '可比样本不足',
  industry_unavailable: '缺少可比行业',
}

function percent(value: number | null | undefined, digits = 2): string {
  return value == null ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(digits)}%`
}

function breadthValue(metric: ReportMetric): string {
  if (metric.value == null) return '待核验'
  return `${metric.value.toFixed(1)}%${metric.representative ? '' : '（样本）'}`
}

function fundAmount(value: number | null): string {
  if (value === null) return '待核验'
  if (value === 0) return '0 元'
  const sign = value > 0 ? '+' : '−'
  const size = Math.abs(value)
  return size >= 1e8 ? `${sign}${decimal.format(size / 1e8)} 亿元` : `${sign}${decimal.format(size / 1e4)} 万元`
}

async function loadDates(): Promise<void> {
  try {
    const response = await getBriefReportDates()
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '交易日历不可用')
    dates.value = response.data.dates
    trading.value = response.data.trading
    today.value = response.data.today
    if (date.value === today.value) date.value = ''
  } catch (error: unknown) {
    dateError.value = error instanceof Error ? error.message : '交易日历不可用'
  }
}

async function load(): Promise<void> {
  const id = ++requestId
  const target = date.value || today.value || undefined
  brief.value = null
  errMsg.value = ''
  if (target === today.value && trading.value === false) {
    loading.value = false
    return
  }
  loading.value = true
  try {
    const response = await getBriefReport(target)
    if (id !== requestId) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得晨报')
    if (target && response.data.trade_date !== target) throw new Error('返回的晨报日期与所选日期不一致')
    if (response.data.rotation && response.data.rotation.trade_date !== response.data.market_as_of) {
      throw new Error('轮动归档日期与晨报行情截止日不一致')
    }
    brief.value = response.data
  } catch (error: unknown) {
    if (id === requestId) errMsg.value = error instanceof Error ? error.message : '晨报读取失败'
  } finally {
    if (id === requestId) loading.value = false
  }
}

function openLatest(): void {
  date.value = dates.value[0] ?? ''
  void load()
}

function selectReportDate(target?: string): void {
  if (!target) return
  const next = target === today.value ? '' : target
  if (next === date.value) return
  date.value = next
  void load()
}

watch(() => props.reportDate, selectReportDate)
onActivated(() => selectReportDate(props.reportDate))

onMounted(async () => {
  await loadDates()
  await load()
})
</script>

<template>
  <div class="brief-page">
    <header class="page-header">
      <h2>盘前晨报</h2>
      <div class="controls">
        <select v-model="date" aria-label="晨报交易日" @change="load">
          <option value="">今天{{ today ? ` ${today}` : '' }}</option>
          <option v-for="day in dates" :key="day" :value="day">{{ day }}</option>
          <option v-if="date && !dates.includes(date)" :value="date">{{ date }}</option>
        </select>
        <button type="button" class="btn" :disabled="loading" @click="load">刷新</button>
      </div>
    </header>

    <p v-if="dateError" class="state">日期选项读取失败。{{ dateError }}</p>
    <p v-if="errMsg" class="state" role="alert">{{ errMsg }}</p>
    <p v-else-if="loading" class="state" role="status">正在读取晨报…</p>
    <section v-else-if="!brief && trading === false && !date" class="report" aria-labelledby="closed-heading">
      <h3 id="closed-heading">今天休市</h3>
      <p>历史晨报可查看对应的盘前行情背景。</p>
      <button v-if="dates.length" type="button" class="btn" @click="openLatest">查看 {{ dates[0] }} 行情回算</button>
    </section>

    <template v-if="brief">
      <section class="report" aria-labelledby="brief-heading">
        <h3 id="brief-heading">{{ brief.mode === 'formal' ? '今天要观察什么' : '盘前行情回算' }}</h3>
        <p class="meta">报表日 {{ brief.trade_date }} · 通达信日线 · 行情截至 {{ brief.market_as_of }} · 生成于 {{ brief.generated_at.slice(11, 19) }}</p>

        <p v-if="brief.status === 'unavailable'" class="state" role="status">
          {{ reasons[brief.reason ?? ''] || '晨报证据未就绪' }}。
          <template v-if="brief.coverage">
            日 K 有效 {{ integer.format(brief.coverage.count) }} 只，前五个开市日峰值 {{ integer.format(brief.coverage.baseline) }} 只。
          </template>
        </p>
        <p v-else-if="brief.mode === 'market_recalculation'" class="state">
            {{ brief.archived ? '已归档的历史行情回算，生成于 ' + brief.generated_at.slice(0, 19).replace('T', ' ') + '（北京时间）。'
              : '本次读取时即时回算。' }}
        </p>
      </section>

      <section class="rotation-context" aria-labelledby="brief-rotation-heading">
        <h3 id="brief-rotation-heading">上一交易日板块轮动</h3>
        <p v-if="!rotation" class="state">{{ brief.market_as_of }} 的轮动证据未随晨报返回。</p>
        <template v-else>
          <p class="meta">
            {{ rotation.trade_date }} 日终归档 · 证据截点 {{ rotation.known_at.slice(0, 16).replace('T', ' ') }}（北京时间）
            <template v-if="rotation.supplemented"> · 旧晨报轮动补算</template>
          </p>
          <p v-if="rotation.status === 'unavailable'" class="state" role="status">{{ rotation.reason }}。</p>
          <template v-for="group in boardGroupKeys" :key="group">
            <p v-if="rotation.groups[group]" class="meta rotation-source">
              <strong>{{ boardGroups[group] }}</strong>
              <template v-if="rotation.groups[group]?.version">
                · 收益 {{ rotation.groups[group]?.version }} · 资金 {{ rotation.groups[group]?.fund_version || '待核验' }}
              </template>
              <template v-if="rotation.groups[group]?.coverage">
                · 状态已核验 {{ rotation.groups[group]?.coverage?.states_observed }}/{{ rotation.groups[group]?.coverage?.board_count }} 个
              </template>
              <template v-if="rotation.groups[group]?.reason"> · {{ rotation.groups[group]?.reason }}</template>
            </p>
          </template>
          <section v-for="stage in rotation.stages" :key="stage.key" class="rotation-stage">
            <h4 :id="`brief-rotation-${stage.key}`">
              {{ stage.label }} <small class="meta">已识别 {{ stage.matched_count }} 个</small>
            </h4>
            <p class="meta">{{ stage.basis }}</p>
            <p v-if="!stage.boards.length" class="state">已核验范围内暂无符合条件的板块。</p>
            <template v-else>
              <div class="table-scroll" role="region" :aria-labelledby="`brief-rotation-${stage.key}`" tabindex="0">
                <table class="rotation-table" :aria-labelledby="`brief-rotation-${stage.key}`">
                  <thead>
                    <tr><th scope="col">板块</th><th scope="col">1 日 / 5 日涨跌</th><th scope="col">主力净额</th><th scope="col">价资与持续性</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="board in stage.boards" :key="board.board_id">
                      <th scope="row">
                        <RouterLink :to="board.evidence_link">{{ board.name }}</RouterLink>
                        <span class="meta rotation-secondary">{{ boardGroups[board.group] }}<template v-if="board.previous_state"> · 前态 {{ board.previous_state }}</template></span>
                      </th>
                      <td>
                        <strong>{{ percent(board.return_1d_pct) }} / {{ percent(board.return_pct) }}</strong>
                        <span v-if="board.excess_1d_pp != null && board.excess_pp != null" class="meta rotation-secondary">
                          相对沪深 300 {{ board.excess_1d_pp.toFixed(2) }} / {{ board.excess_pp.toFixed(2) }} 个百分点
                        </span>
                      </td>
                      <td>
                        <strong>5 日 {{ fundAmount(board.net_inflow_cny) }}</strong>
                        <span class="meta rotation-secondary">1 日 {{ fundAmount(board.net_inflow_1d_cny) }}</span>
                        <span v-if="board.fund_observed_days" class="meta rotation-secondary">{{ board.fund_positive_days }}/{{ board.fund_observed_days }} 日净流入 · 核验 {{ board.fund_observed_days }}/{{ rotation.window }} 日</span>
                      </td>
                      <td class="rotation-interpretation">
                        {{ board.price_flow }}
                        <span class="meta rotation-secondary">{{ board.duration }}</span>
                        <span v-if="board.breadth_pct != null" class="meta rotation-secondary">5 日上涨广度 {{ board.breadth_pct.toFixed(1) }}%</span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p v-if="brief.mode === 'formal'" class="state">{{ stage.watch }}</p>
            </template>
          </section>
        </template>
      </section>

      <section v-if="market" class="market-context" aria-label="盘前市场背景">
        <h3>行情背景</h3>
        <dl>
          <div><dt>沪深 300 · 1 日</dt><dd>{{ market.r1?.value == null ? '待核验' : percent(market.r1.value) }}</dd></div>
          <div><dt>沪深 300 · 5 日</dt><dd>{{ market.r5?.value == null ? '待核验' : percent(market.r5.value) }}</dd></div>
          <div v-if="breadth?.representative && breadth.value != null"><dt>上涨占比</dt><dd>{{ breadth.value.toFixed(1) }}%</dd></div>
          <div v-if="market.turnover_ratio?.value != null"><dt>成交额 / 前五日均值</dt><dd>{{ market.turnover_ratio.value.toFixed(2) }} 倍</dd></div>
          <template v-if="brief.mode === 'market_recalculation'">
            <div v-if="market.amount?.value != null"><dt>A 股成交额</dt><dd>{{ decimal.format(market.amount.value / 1e8) }} 亿元</dd></div>
            <div v-if="brief.coverage && brief.coverage.baseline > 0">
              <dt>日 K 有效 / 覆盖基准</dt>
              <dd>{{ integer.format(brief.coverage.count) }} / {{ integer.format(brief.coverage.baseline) }} 只</dd>
            </div>
          </template>
        </dl>
        <p v-if="breadth && !breadth.representative" class="meta">上涨占比待核验 · {{ breadth.valid }}/{{ breadth.candidates }} 只通过同批校验</p>
        <div v-if="brief.mode === 'market_recalculation' && breadthByDay.length" class="table-scroll"
             role="region" aria-labelledby="brief-breadth-caption" tabindex="0">
          <table class="breadth-table">
            <caption id="brief-breadth-caption">近五个交易日市场广度</caption>
            <thead>
              <tr><th scope="col">交易日</th><th scope="col">上涨占比</th><th scope="col">有效 / 候选</th></tr>
            </thead>
            <tbody>
              <tr v-for="metric in breadthByDay" :key="metric.as_of">
                <th scope="row">{{ metric.as_of }}</th>
                <td>
                  {{ breadthValue(metric) }}
                  <span v-if="!metric.representative && metric.reason" class="meta breadth-reason">
                    {{ reasons[metric.reason] || '待核验' }}
                  </span>
                </td>
                <td>{{ integer.format(metric.valid) }} / {{ integer.format(metric.candidates) }} 只</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <details v-if="brief.mode === 'formal' && brief.picks" class="research">
        <summary>多因子研究候选（{{ picks.length }} 只）</summary>
        <div class="table-scroll">
          <table v-if="picks.length">
            <thead><tr><th scope="col">标的</th><th scope="col">行业</th><th scope="col">分数</th><th scope="col">动量</th></tr></thead>
            <tbody>
              <tr v-for="pick in picks" :key="pick.stock_code">
                <td><RouterLink :to="`/stock/${pick.stock_code}`">{{ pick.stock_name || pick.stock_code }}</RouterLink></td>
                <td>{{ pick.industry }}</td><td>{{ pick.score.toFixed(2) }}</td><td>{{ percent(pick.momentum_pct) }}</td>
              </tr>
            </tbody>
          </table>
          <p v-else>{{ brief.picks.error || '暂无符合条件的研究候选。' }}</p>
        </div>
        <p v-if="brief.picks.note" class="meta">{{ brief.picks.note }}</p>
      </details>
    </template>
  </div>
</template>

<style scoped>
.brief-page { padding: var(--space-4) var(--space-5); height: 100%; overflow-y: auto; }
.page-header, .controls { display: flex; align-items: center; flex-wrap: wrap; gap: var(--space-2); }
.page-header { justify-content: space-between; margin-bottom: var(--space-4); }
.page-header h2 { margin: 0; font-size: var(--text-lg); font-weight: 600; }
.controls select, .btn {
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font: inherit;
}
.btn, summary { cursor: pointer; }
.btn:hover:not(:disabled), summary:hover { color: var(--color-primary-hover); }
.btn:disabled { cursor: default; opacity: .55; }
.report, .rotation-context, .market-context, .research {
  padding: var(--space-4) var(--space-5);
  margin-bottom: var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-surface);
}
.report h3, .rotation-context h3, .market-context h3 { margin: 0 0 var(--space-2); font-size: var(--text-lg); }
.report p, .rotation-context p, .market-context p { margin: var(--space-2) 0; }
.rotation-stage { border-top: 1px solid var(--color-border); margin-top: var(--space-4); }
.rotation-stage h4 { margin: var(--space-3) 0 var(--space-2); font-size: var(--text-md); }
.rotation-stage h4 small { margin-inline-start: var(--space-2); font-weight: 400; }
.rotation-table { font-variant-numeric: tabular-nums; border-collapse: separate; border-spacing: 0; }
.rotation-table th, .rotation-table td { vertical-align: top; }
.rotation-table th:first-child { position: sticky; inset-inline-start: 0; background: var(--color-surface); }
.rotation-table .rotation-interpretation { min-inline-size: 12rem; white-space: normal; }
.rotation-secondary { display: block; margin-block-start: var(--space-1); font-weight: 400; }
.state { color: var(--color-text-secondary); overflow-wrap: anywhere; }
.meta { color: var(--color-text-secondary); font-size: var(--text-sm); }
a { color: var(--color-primary-hover); text-underline-offset: 2px; }
.market-context dl { display: flex; flex-wrap: wrap; gap: var(--space-4) var(--space-6); margin: 0; }
.market-context dt { color: var(--color-text-secondary); }
.market-context dd { margin: var(--space-1) 0 0; font-weight: 600; font-variant-numeric: tabular-nums; }
.research summary { font-weight: 600; }
.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; margin-top: var(--space-3); }
th, td { text-align: left; padding: var(--space-2); border-bottom: 1px solid var(--color-border-light); white-space: nowrap; }
.breadth-table { font-variant-numeric: tabular-nums; }
.breadth-table caption { caption-side: top; text-align: start; font-weight: 600; padding-block-end: var(--space-2); }
.breadth-table th, .breadth-table td { padding-inline: 0 var(--space-3); }
.breadth-table tbody th { font-weight: 400; }
.breadth-reason { display: block; white-space: normal; }
</style>
