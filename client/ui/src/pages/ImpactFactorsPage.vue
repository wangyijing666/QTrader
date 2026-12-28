<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter, type LocationQueryRaw } from 'vue-router'
import {
  loadFactorCatalog, loadFactorDetail, loadFactorReport, loadImpactMarket, loadSelectionCatalog, submitFactorResearch,
  type FactorChoice, type FactorDetail, type FactorReport, type ImpactObservation, type SelectionFactor,
} from '@/api/impactFactors'
import FactorCatalog from './impact/FactorCatalog.vue'
import FactorSelection from './impact/FactorSelection.vue'
import IndustryReplay from './impact/IndustryReplay.vue'
import FactorRegimes from './impact/FactorRegimes.vue'

const route = useRoute()
const router = useRouter()
const observation = ref<ImpactObservation>()
const report = ref<FactorReport>()
const detail = ref<FactorDetail>()
const loading = ref(false)
const requestError = ref('')
const submitError = ref('')
const submitting = ref(false)
const start = ref('')
const end = ref('')
const split = ref('')
const catalog = ref<FactorChoice[]>([])
const loadingCatalog = ref(false)
const catalogError = ref('')
const selectionCatalog = ref<SelectionFactor[]>([])
const loadingSelectionCatalog = ref(false)
const selectionCatalogError = ref('')
const selectedFactors = ref<string[]>([])
const factorPicker = ref<HTMLFieldSetElement>()
const stock = ref('')
const refresh = ref(0)
const segment = ref<'early' | 'out_of_sample'>('out_of_sample')
const holdingPeriod = ref(0)
const showGroups = ref(false)
let request = 0
let poll: ReturnType<typeof setTimeout> | undefined

function query(key: string): string {
  const value = route.query[key]
  return typeof value === 'string' ? value : ''
}

const isResearch = computed(() => query('view') === 'research')
const isIndustryReplay = computed(() => isResearch.value && query('study') === 'industry-replay')
const isRegimes = computed(() => isResearch.value && query('study') === 'regimes')
const isFactorResearch = computed(() => isResearch.value && !isIndustryReplay.value && !isRegimes.value)
const isSelection = computed(() => query('view') === 'selection')
const isCatalog = computed(() => query('view') === 'catalog')
const isMarket = computed(() => !isResearch.value && !isSelection.value && !isCatalog.value)
const scope = computed(() => query('scope') || 'market')
const marketQuery = computed(() => Object.fromEntries(
  ['scope', 'board_id', 'date', 'mode', 'known_at'].flatMap((key) => query(key) ? [[key, query(key)]] : []),
))
const activeDay = computed(() => report.value?.daily?.find((day) => day.signal_date === query('signal_date')))
const visibleMetrics = computed(() => (report.value?.metrics || []).filter((metric) =>
  metric.segment === segment.value && (!holdingPeriod.value || holdingPeriod.value === metric.holding_days)))
const topComparison = computed(() => report.value?.selection_comparison)
const visibleTopMetrics = computed(() => (topComparison.value?.summary || []).filter((metric) =>
  metric.segment === segment.value && (!holdingPeriod.value || holdingPeriod.value === metric.holding_days)))
const statuses: Record<string, string> = {
  ready: '可用', partial: '覆盖不足', unavailable: '不可用', verified_empty: '已核验无结果',
  running: '计算中', no_metrics: '无可用指标', failed: '任务失败', no_report: '暂无报告',
}
const legacyNames: Record<string, string> = { momentum_20d: '20 日动量', low_vol_20d: '20 日低波动' }
const factorGroups = computed(() => {
  const groups = new Map<string, FactorChoice[]>()
  for (const choice of catalog.value) {
    if (!groups.has(choice.category)) groups.set(choice.category, [])
    groups.get(choice.category)?.push(choice)
  }
  return Array.from(groups, ([name, factors]) => ({ name, factors }))
})
const factorDefinitions = computed(() => new Map(
  [...catalog.value, ...(report.value?.parameters?.factor_definitions || [])].map((factor) => [factor.key, factor]),
))
const gapName: Record<string, string> = {
  identity_unknown: '身份不明', not_a_share: '非 A 股', existence_unverified: '当日存续未核验', outside_listing: '当日尚未上市',
  short_listing: '上市未满 21 个交易日', zero_volume: '零成交或停牌', bar_missing_or_invalid: '行情缺失或非法',
  adjustment_unverified: '复权缺证', out_of_sample_boundary: '跨样本外边界', not_mature: '收益终点未到',
  calendar_unverified: '日历缺证', ready: '可用',
}

function errorText(error: unknown): string {
  const response = error as { response?: { data?: { msg?: string } }; message?: string }
  return response?.response?.data?.msg || response?.message || '读取失败'
}

function value(n?: number | null, digits = 0): string {
  return n == null ? '—' : n.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}

function percent(n?: number | null, factor = 1): string {
  return n == null ? '—' : `${value(n * factor, 2)}%`
}

function money(n?: number | null): string {
  return n == null ? '—' : `${value(n / 1e8, 2)} 亿`
}

function factorName(key: string): string {
  return factorDefinitions.value.get(key)?.name || legacyNames[key] || key
}

function factorValue(key: string, raw: number): string {
  const unit = factorDefinitions.value.get(key)?.unit
  if (unit === 'ratio') return percent(raw, 100)
  if (unit === 'cny') return money(raw)
  if (unit === 'times') return `${value(raw, 3)} 倍`
  return value(raw, unit === 'points' ? 2 : 6)
}

function clock(stamp?: string | null): string {
  return stamp ? stamp.replace('T', ' ').slice(0, 19) : '—'
}

function setQuery(changes: LocationQueryRaw): void {
  void router.push({ query: { ...route.query, ...changes } })
}

function changeMarket(key: string, event: Event): void {
  const selected = (event.target as HTMLInputElement | HTMLSelectElement).value || undefined
  if (key === 'scope') setQuery({ scope: selected === 'market' ? undefined : selected, board_id: undefined })
  else if (key === 'date') setQuery({ date: selected, known_at: undefined })
  else setQuery({ [key]: selected })
}

async function reload(quiet = false): Promise<void> {
  const id = ++request
  clearTimeout(poll)
  requestError.value = ''
  if (!quiet) {
    loading.value = true
    observation.value = undefined
    report.value = undefined
    detail.value = undefined
  }
  if (!isMarket.value && !isFactorResearch.value) {
    loading.value = false
    return
  }
  try {
    if (isMarket.value) {
      const response = await loadImpactMarket(marketQuery.value)
      if (id !== request) return
      if (response.code !== 200) throw new Error(response.msg || '市场观察读取失败')
      observation.value = response.data
      return
    }
    const runId = query('run_id')
    const signal = query('signal_date')
    const code = query('stock_code')
    stock.value = code
    const response = await loadFactorReport(runId || undefined)
    if (id !== request) return
    if (response.code !== 200) throw new Error(response.msg || '报告读取失败')
    const data = response.data
    report.value = data
    if (data?.status === 'running') poll = setTimeout(() => void reload(true), 1800)
    if (signal && data?.run_id && data.daily?.some((item) => item.signal_date === signal)) {
      const reading = await loadFactorDetail(data.run_id, signal, code || undefined)
      if (id === request) detail.value = reading.data
    }
  } catch (error) {
    if (id === request) requestError.value = errorText(error)
  } finally {
    if (id === request) loading.value = false
  }
}

async function readCatalog(): Promise<void> {
  if (loadingCatalog.value || catalog.value.length) return
  loadingCatalog.value = true
  catalogError.value = ''
  try {
    const response = await loadFactorCatalog()
    if (response.code !== 200 || !response.data?.factors.length) {
      throw new Error(response.msg || '因子目录暂不可用')
    }
    catalog.value = response.data.factors
    const key = query('factor')
    selectedFactors.value = isFactorResearch.value && catalog.value.some((factor) => factor.key === key)
      ? [key] : catalog.value.filter((factor) => factor.recommended).map((factor) => factor.key)
  } catch (error) {
    catalogError.value = errorText(error)
  } finally {
    loadingCatalog.value = false
  }
}

async function readSelectionFactors(): Promise<void> {
  if (loadingSelectionCatalog.value || selectionCatalog.value.length) return
  loadingSelectionCatalog.value = true
  selectionCatalogError.value = ''
  try {
    const response = await loadSelectionCatalog()
    if (response.code !== 200 || !response.data?.factors?.length) {
      throw new Error(response.msg || '因子目录暂不可用')
    }
    selectionCatalog.value = response.data.factors
  } catch (error) {
    selectionCatalogError.value = errorText(error)
  } finally {
    loadingSelectionCatalog.value = false
  }
}

async function submit(): Promise<void> {
  if (submitting.value) return
  if (!selectedFactors.value.length) {
    submitError.value = '请至少选择一个因子'
    factorPicker.value?.querySelector('input')?.focus()
    return
  }
  submitting.value = true
  submitError.value = ''
  try {
    const response = await submitFactorResearch({
      start_date: start.value, end_date: end.value, out_of_sample_start: split.value,
      factor_keys: selectedFactors.value,
    })
    const id = response.data?.run_id
    if (!id) throw new Error(response.msg || '另一份研究正在运行，请在任务中心查看')
    if (isFactorResearch.value) {
      if (query('run_id') === id && !query('signal_date')) refresh.value += 1
      else setQuery({ run_id: id, signal_date: undefined, stock_code: undefined })
    }
  } catch (error) {
    submitError.value = errorText(error)
  } finally {
    submitting.value = false
  }
}

watch([() => route.fullPath, refresh], () => void reload(), { immediate: true })
watch([isFactorResearch, () => query('factor')], ([active, key]) => {
  if (!active) return
  if (catalog.value.some((factor) => factor.key === key)) selectedFactors.value = [key]
  else void readCatalog()
}, { immediate: true })
watch([isSelection, isCatalog], ([selection, catalogView]) => {
  if (selection || catalogView) void readSelectionFactors()
}, { immediate: true })
onBeforeUnmount(() => {
  request += 1
  clearTimeout(poll)
})
</script>

<template>
  <div class="impact-page">
    <header class="impact-header">
      <nav class="view-nav" aria-label="影响因子视图">
        <RouterLink :to="{ path: '/impact-factors', query: { view: 'selection' } }" :aria-current="isSelection ? 'page' : undefined">多因子选股</RouterLink>
        <RouterLink :to="{ path: '/impact-factors', query: { view: 'catalog' } }" :aria-current="isCatalog ? 'page' : undefined">因子库</RouterLink>
        <RouterLink :to="{ path: '/impact-factors', query: { view: 'research' } }" :aria-current="isResearch ? 'page' : undefined">因子研究</RouterLink>
        <RouterLink :to="{ path: '/impact-factors' }" :aria-current="isMarket ? 'page' : undefined">市场观察</RouterLink>
      </nav>
    </header>
    <nav v-if="isResearch" class="research-nav" aria-label="因子研究视图">
      <RouterLink :to="{ query: { view: 'research' } }" :aria-current="isFactorResearch ? 'page' : undefined">因子检验</RouterLink>
      <RouterLink :to="{ query: { view: 'research', study: 'industry-replay' } }"
                  :aria-current="isIndustryReplay ? 'page' : undefined">强势行业复验</RouterLink>
      <RouterLink :to="{ query: { view: 'research', study: 'regimes' } }"
                  :aria-current="isRegimes ? 'page' : undefined">行情适用性</RouterLink>
    </nav>

    <FactorSelection v-if="isSelection" :catalog="selectionCatalog" :factor="query('factor')"
      :catalog-error="selectionCatalogError" @retry-catalog="readSelectionFactors" />
    <FactorCatalog v-else-if="isCatalog" :catalog="selectionCatalog" :loading="loadingSelectionCatalog"
      :error="selectionCatalogError" @retry="readSelectionFactors" />
    <template v-else-if="isMarket">
      <section class="panel toolbar" aria-label="市场观察筛选">
        <label><span id="impact-scope-label">观察对象</span>
          <select aria-labelledby="impact-scope-label" :value="scope" @change="changeMarket('scope', $event)">
            <option value="market">大盘</option><option value="industry">行业</option><option value="concept">重点概念</option>
          </select>
        </label>
        <label v-if="scope !== 'market'"><span id="impact-board-label">板块</span>
          <select aria-labelledby="impact-board-label" :value="query('board_id')" @change="changeMarket('board_id', $event)">
            <option value="">选择板块</option>
            <option v-if="query('board_id') && !observation?.boards?.some((board) => board.board_id === query('board_id'))"
                    :value="query('board_id')">{{ query('board_id') }}</option>
            <option v-for="board in observation?.boards" :key="board.board_id" :value="board.board_id">{{ board.name }}</option>
          </select>
        </label>
        <label>交易日期
          <input type="date" :value="query('date')" @change="changeMarket('date', $event)">
        </label>
        <label><span id="impact-mode-label">行情模式</span>
          <select aria-labelledby="impact-mode-label" :value="query('mode')" @change="changeMarket('mode', $event)">
            <option value="">自动</option><option value="intraday">盘中</option><option value="daily">日终</option>
          </select>
        </label>
        <button type="button" @click="setQuery({ date: undefined, known_at: undefined })">回到当前观察</button>
      </section>

      <p v-if="loading" class="status" role="status">正在读取市场证据…</p>
      <p v-else-if="requestError" class="error" role="alert">{{ requestError }}</p>
      <div v-else-if="observation" class="market-grid">
        <section class="panel market-overview">
          <div class="section-heading">
            <h2>{{ observation.board?.name || (scope === 'market' ? 'A 股大盘' : '板块表现') }}</h2>
            <span class="state" :data-status="observation.market.status">{{ statuses[observation.market.status] }}</span>
          </div>
          <p class="context">
            {{ observation.trade_date }} · {{ observation.mode === 'daily' ? '日终' : '盘中' }}
            · 证据截至 {{ clock(observation.known_at) }} 北京时间
          </p>
          <dl v-if="scope === 'market'" class="metrics">
            <div><dt>上涨</dt><dd class="up">{{ value(observation.market.breadth?.up_count) }}</dd></div>
            <div><dt>下跌</dt><dd class="down">{{ value(observation.market.breadth?.down_count) }}</dd></div>
            <div><dt>平盘</dt><dd>{{ value(observation.market.breadth?.flat_count) }}</dd></div>
            <div><dt>全市场成交额</dt><dd>{{ money(observation.market.breadth?.amount_cny) }}</dd></div>
            <div><dt>沪深 300</dt><dd>{{ percent(observation.market.benchmark?.return_pct) }}</dd></div>
          </dl>
          <dl v-else class="metrics">
            <div><dt>板块涨跌</dt><dd>{{ percent(observation.board?.return_pct) }}</dd></div>
            <div><dt>沪深 300</dt><dd>{{ percent(observation.market.benchmark?.return_pct) }}</dd></div>
            <div><dt>相对表现</dt><dd>{{ observation.board?.excess_pp == null ? '—' : value(observation.board.excess_pp, 2) + ' 个百分点' }}</dd></div>
            <div v-if="observation.mode === 'daily'"><dt>主力净额</dt><dd>{{ money(observation.funds?.net_inflow_cny) }}</dd></div>
            <div v-if="observation.mode === 'daily'"><dt>大单净额</dt><dd>{{ money(observation.funds?.large_net_inflow_cny) }}</dd></div>
            <div v-if="observation.mode === 'daily'"><dt>超大单净额</dt><dd>{{ money(observation.funds?.super_large_net_inflow_cny) }}</dd></div>
          </dl>
          <p v-if="observation.market.breadth" class="context">
            涨跌家数覆盖 {{ value(observation.market.breadth.valid_count) }} / {{ value(observation.market.breadth.candidate_count) }} 只。
            金额覆盖 {{ value(observation.market.breadth.amount_valid_count) }} 只。
          </p>
          <p v-if="observation.market.reason" class="context">{{ observation.market.reason }}</p>
          <p v-if="observation.funds?.reason" class="context">{{ observation.funds.reason }}</p>
          <div class="evidence-links">
            <span v-if="observation.market.source">{{ observation.market.source }} · {{ clock(observation.market.as_of) }}</span>
            <RouterLink :to="observation.evidence_link">固定时点</RouterLink>
            <RouterLink v-if="observation.board?.evidence_link" :to="observation.board.evidence_link">轮动归档</RouterLink>
            <RouterLink v-if="observation.funds?.evidence_link" :to="observation.funds.evidence_link">资金归档</RouterLink>
          </div>
        </section>

        <section class="panel">
          <div class="section-heading"><h2>财联社快讯</h2><span class="state" :data-status="observation.news.status">{{ statuses[observation.news.status] }}</span></div>
          <p v-if="observation.news.reason" class="context">{{ observation.news.reason }}</p>
          <div class="event-list">
            <details v-for="item in observation.news.items" :key="item.news_id" class="event">
              <summary><time :datetime="item.published_at">{{ clock(item.published_at).slice(11) }}</time> {{ item.title }}</summary>
              <p v-if="item.body && item.body !== item.title">{{ item.body }}</p>
              <div class="evidence-links">
                <span>首次可见 {{ clock(item.first_seen_at) }}<template v-if="item.post_close"> · 盘后</template></span>
                <a :href="item.url" target="_blank" rel="noopener noreferrer">财联社原文</a>
              </div>
            </details>
          </div>
          <details v-if="observation.news.scans?.length" class="coverage-details">
            <summary>扫描计划与覆盖缺口</summary>
            <ul class="scan-list">
              <li v-for="scan in observation.news.scans" :key="scan.slot_at">{{ clock(scan.slot_at).slice(11, 16) }} · {{ scan.reason || statuses[scan.status] || scan.status }}</li>
            </ul>
          </details>
        </section>

        <section class="panel">
          <div class="section-heading">
            <h2>{{ observation.schedule.window === 'upcoming' ? '未来七日排期' : '历史当日排期' }}</h2>
            <span class="state" :data-status="observation.schedule.status">{{ statuses[observation.schedule.status] }}</span>
          </div>
          <p class="context">{{ observation.schedule.start }} 起<span v-if="observation.schedule.reason"> · {{ observation.schedule.reason }}</span></p>
          <ul class="event-list schedule-list">
            <li v-for="item in observation.schedule.events" :key="item.event_id" class="event">
              <span class="context">{{ item.event_date }} {{ item.event_time || '日期粒度' }} {{ item.date_timezone }}</span>
              <a :href="item.source_url" target="_blank" rel="noopener noreferrer">{{ item.title }}</a>
              <small v-if="item.period || item.unit" class="context">{{ item.period }} {{ item.unit }}</small>
              <small class="context" v-if="item.previous_value || item.forecast_value || item.actual_value">
                前值 {{ item.previous_value ?? '—' }} · 预期 {{ item.forecast_value ?? '—' }} · 实际 {{ item.actual_value ?? '—' }}
              </small>
              <small class="context">该版本可见 {{ clock(item.visible_at) }}</small>
            </li>
          </ul>
        </section>
      </div>
    </template>

    <IndustryReplay v-else-if="isIndustryReplay" />
    <FactorRegimes v-else-if="isRegimes" />
    <div v-else class="research-view">
      <form class="panel study-form" aria-labelledby="study-title" method="post" @submit.prevent="submit">
        <h2 id="study-title">研究设置</h2>
        <fieldset v-if="catalog.length" ref="factorPicker" class="factor-picker" :disabled="submitting">
          <legend>研究因子 · 已选 {{ selectedFactors.length }} 项</legend>
          <div class="catalog-actions">
            <button type="button" @click="selectedFactors = catalog.map((factor) => factor.key)">全选 {{ catalog.length }} 项</button>
            <button type="button" @click="selectedFactors = catalog.filter((factor) => factor.recommended).map((factor) => factor.key)">恢复默认</button>
          </div>
          <div class="factor-groups">
            <div v-for="group in factorGroups" :key="group.name" class="factor-group">
              <h3>{{ group.name }}</h3>
              <label v-for="choice in group.factors" :key="choice.key" class="factor-choice">
                <input v-model="selectedFactors" name="factor_keys" type="checkbox" :value="choice.key"
                  :aria-describedby="`impact-formula-${choice.key}`" @change="submitError = ''">
                <span>{{ choice.name }}<small :id="`impact-formula-${choice.key}`">{{ choice.formula }}</small></span>
              </label>
            </div>
          </div>
        </fieldset>
        <p v-else-if="loadingCatalog" class="status" role="status">正在读取因子目录…</p>
        <div v-else-if="catalogError" class="evidence-links">
          <span class="error" role="alert">{{ catalogError }}</span>
          <button type="button" @click="readCatalog">重试读取目录</button>
        </div>
        <div class="toolbar">
          <label>首个信号日<input v-model="start" name="start_date" type="date" required></label>
          <label>末个信号日<input v-model="end" name="end_date" type="date" :min="start || undefined" required></label>
          <label>样本外起始日<input v-model="split" name="out_of_sample_start" type="date" :min="start || undefined" :max="end || undefined" required></label>
          <button class="primary" type="submit" :disabled="submitting || !catalog.length">{{ submitting ? '正在提交…' : '运行因子检验' }}</button>
        </div>
      </form>
      <p v-if="submitError" class="error" role="alert">{{ submitError }}</p>
      <p v-if="loading" class="status" role="status">正在读取研究报告…</p>
      <p v-else-if="requestError" class="error" role="alert">{{ requestError }}</p>
      <section v-if="report" class="panel">
        <div class="section-heading">
          <h2>{{ report.parameters?.formula_version === 'dual_factor_v1' ? '双因子检验报告' : '因子检验报告' }}</h2><span class="state" role="status" :data-status="report.status">{{ statuses[report.status] }}</span>
        </div>
        <p v-if="report.reason" class="context">{{ report.reason }}</p>
        <p v-if="report.parameters" class="context">
          {{ report.parameters.start_date }} 至 {{ report.parameters.end_date }} · 样本外自 {{ report.parameters.out_of_sample_start }}
        </p>
        <div v-if="report.run_id" class="evidence-links">
          <RouterLink :to="report.evidence_link || { query: { view: 'research', run_id: report.run_id } }">报告编号 {{ report.run_id }}</RouterLink>
        </div>
        <p v-if="report.coverage" class="context">{{ report.coverage.signal_days }} 个信号日 · {{ report.factor_coverage ? '有效价格观测' : '有效因子观测' }} {{ value(report.coverage.factor_observations) }} / {{ value(report.coverage.candidate_observations) }}</p>
        <details v-if="report.factor_coverage" class="coverage-details">
          <summary>所选因子覆盖</summary>
          <div class="table-window" tabindex="0" role="region" aria-labelledby="impact-coverage-caption">
            <table>
              <caption id="impact-coverage-caption">因子输入与预处理</caption>
              <thead><tr><th scope="col">因子</th><th scope="col">原值可算</th><th scope="col">预处理有效</th><th scope="col">输入缺项</th></tr></thead>
              <tbody>
                <tr v-for="(counts, key) in report.factor_coverage" :key="key">
                  <th scope="row">{{ factorName(key) }}</th><td>{{ value(counts.computed) }}</td>
                  <td>{{ value(counts.prepared) }}</td><td>{{ value(counts.missing) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
        <details v-if="report.factor_correlations?.length" class="coverage-details">
          <summary>样本外因子相关性</summary>
          <div class="table-window" tabindex="0" role="region" aria-labelledby="impact-correlation-caption">
            <table>
              <caption id="impact-correlation-caption">逐日等权 Spearman 秩相关</caption>
              <thead><tr><th scope="col">因子对</th><th scope="col">平均秩相关</th><th scope="col">有效日</th><th scope="col">配对观测</th></tr></thead>
              <tbody>
                <tr v-for="pair in report.factor_correlations" :key="`${pair.left}/${pair.right}`">
                  <th scope="row">{{ factorName(pair.left) }} / {{ factorName(pair.right) }}</th>
                  <td>{{ value(pair.rank_correlation, 4) }}</td><td>{{ value(pair.days) }}</td><td>{{ value(pair.paired) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
        <div v-if="report.metrics?.length" class="toolbar report-filters">
          <label>样本段<select v-model="segment"><option value="out_of_sample">样本外</option><option value="early">较早样本</option></select></label>
          <label>持有期<select v-model="holdingPeriod">
            <option :value="0">全部期限</option><option v-for="days in [1, 5, 10]" :key="days" :value="days">{{ days }} 日</option>
          </select></label>
          <label class="report-check"><input v-model="showGroups" type="checkbox">展开五分组收益</label>
        </div>
        <div v-if="visibleMetrics.length" class="table-window" tabindex="0" role="region" aria-label="因子检验指标，可横向滚动">
          <table>
            <thead><tr>
              <th scope="col">因子</th><th scope="col">期限</th><th scope="col">有效 IC 日</th><th scope="col">Rank IC</th><th scope="col">ICIR</th>
              <template v-if="showGroups"><th v-for="group in 5" :key="group" scope="col">组 {{ group }}</th></template>
              <th scope="col">组 5 − 组 1</th>
            </tr></thead>
            <tbody>
              <tr v-for="row in visibleMetrics" :key="[row.factor_key, row.holding_days, row.segment].join('-')">
                <th scope="row">{{ factorName(row.factor_key) }}</th><td>{{ row.holding_days }} 日</td>
                <td>{{ row.ic_days }}</td><td>{{ value(row.ic_mean, 4) }}</td>
                <td>{{ value(row.icir, 4) }}<small v-if="row.icir_reference_only" class="sample-note">样本不足</small></td>
                <template v-if="showGroups">
                  <td v-for="group in row.groups" :key="group.group" :title="group.days + ' 个有效日，' + group.count + ' 份有效标签'">{{ percent(group.return, 100) }}</td>
                </template>
                <td>{{ percent(row.spread, 100) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else-if="report.metrics?.length" class="context">该样本段和持有期暂无已归档指标。</p>
        <p v-if="visibleMetrics.length" class="context">组 1 为最低因子值组，组 5 为最高。收益为费前统计，5 日和 10 日窗口有重叠。</p>
        <div v-if="topComparison" class="top-comparison">
          <h3 id="impact-top-comparison">全 A 同池 Top 5 对照</h3>
          <p v-if="topComparison.limitations.length" class="context">{{ topComparison.limitations.join(' · ') }}</p>
          <div class="table-window" tabindex="0" role="region" aria-labelledby="impact-top-comparison">
            <table>
              <thead><tr>
                <th scope="col">方案</th><th scope="col">持有期</th><th scope="col">有效／计划日</th>
                <th scope="col">Top 5 均值</th><th scope="col">同池等权</th><th scope="col">超额（百分点）</th><th scope="col">正超额日</th>
              </tr></thead>
              <tbody>
                <tr v-for="row in visibleTopMetrics" :key="[row.recipe, row.holding_days].join('-')">
                  <th scope="row">{{ topComparison.recipes[row.recipe]?.name }}</th>
                  <td>{{ row.holding_days }} 日</td><td>{{ row.matched_days }}／{{ row.eligible_days }}</td>
                  <td>{{ percent(row.top_mean, 100) }}</td><td>{{ percent(row.pool_mean, 100) }}</td>
                  <td>{{ row.excess_mean == null ? '—' : value(100 * row.excess_mean, 3) }}</td>
                  <td>{{ row.matched_days ? row.positive_days : '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <p v-if="report.input_version" class="context version">
          输入版本 {{ report.input_version }} · 截止 {{ clock(report.captured_at) }}
          <template v-if="report.parameters?.talib_version"> · TA-Lib {{ report.parameters.talib_version }}</template>
        </p>
      </section>
      <section v-if="report?.daily?.length" class="panel">
        <h2>逐日复算证据</h2>
        <div class="toolbar inline">
          <label><span id="impact-signal-label">信号日</span>
            <select aria-labelledby="impact-signal-label" :value="query('signal_date')" @change="setQuery({ run_id: report?.run_id, signal_date: ($event.target as HTMLSelectElement).value || undefined, stock_code: undefined })">
              <option value="">选择信号日</option>
              <option v-for="day in report.daily" :key="day.signal_date" :value="day.signal_date">{{ day.signal_date }}</option>
            </select>
          </label>
          <form v-if="activeDay" class="toolbar inline" @submit.prevent="setQuery({ stock_code: stock.trim().toUpperCase() || undefined })">
            <label>证券代码<input v-model="stock" placeholder="000001.SZ" :maxlength="9"></label>
            <button type="submit">读取逐股证据</button>
          </form>
        </div>
        <template v-if="activeDay">
          <p class="context">
            候选 {{ value(activeDay.candidate_count) }} · 有效 {{ value(activeDay.factor_count) }}
            · 当时可见 {{ value(activeDay.knowledge.point_in_time) }} · 历史重建 {{ value(activeDay.knowledge.historical_reconstruction) }}
          </p>
          <p class="context">
            {{ activeDay.factor_window[0] }} 至 {{ activeDay.signal_date }} · {{ activeDay.factor_adjustment.qfq_version }}
          </p>
          <p class="context version">因子调整快照 {{ activeDay.factor_adjustment.adjustment_snapshot_id }}</p>
          <details v-if="activeDay.selection_comparison">
            <summary>逐日组合入选名单 · 同池 {{ value(activeDay.selection_comparison.candidate_count) }} 只</summary>
            <ul class="gap-list">
              <li v-for="(picks, key) in activeDay.selection_comparison.picks" :key="key">
                {{ topComparison?.recipes[key]?.name }} {{ picks.map((pick) => pick.code).join('、') }}
              </li>
            </ul>
          </details>
          <ul class="gap-list">
            <li v-for="(count, reason) in activeDay.exclusions" v-show="count" :key="reason">{{ gapName[reason] || reason }} {{ count }}</li>
          </ul>
          <div v-if="detail?.stock">
            <h3>{{ detail.stock.code }}</h3>
            <p v-if="detail.stock.reason" class="context">{{ gapName[detail.stock.reason] || detail.stock.reason }}</p>
            <ul class="gap-list">
              <li v-for="(factor, key) in detail.stock.factors" :key="key">{{ factorName(key) }} {{ factorValue(key, factor.raw) }} · Z {{ value(factor.z_score, 4) }} · 组 {{ value(factor.group) }}</li>
              <li v-for="key in detail.stock.factor_gaps" :key="key">{{ factorName(key) }} · 输入缺项</li>
            </ul>
            <div v-if="detail.stock.labels" class="table-window">
              <table>
                <thead><tr><th>期限</th><th>进入日</th><th>退出日</th><th>复权进入开盘价</th><th>复权退出开盘价</th><th>标签收益</th></tr></thead>
                <tbody><tr v-for="(label, h) in detail.stock.labels" :key="h">
                  <th scope="row">{{ h }} 日</th><td>{{ activeDay.labels[h]?.entry_date || '—' }}</td><td>{{ activeDay.labels[h]?.exit_date || '—' }}</td>
                  <td>{{ value(label.adjusted_opens?.[0], 4) }}</td><td>{{ value(label.adjusted_opens?.[1], 4) }}</td>
                  <td>{{ label.status === 'ready' ? percent(label.value, 100) : gapName[label.status] || label.status }}</td>
                </tr></tbody>
              </table>
            </div>
            <details>
              <summary>冻结价格窗</summary>
              <div class="table-window" tabindex="0" aria-label="冻结价格明细，可横向滚动">
                <table>
                  <thead><tr><th>交易日</th><th>原始开盘价</th><th>原始最高价</th><th>原始最低价</th><th>原始收盘价</th><th>复权收盘价</th><th>成交量（股）</th><th>成交额</th></tr></thead>
                  <tbody><tr v-for="(day, index) in activeDay.factor_window" :key="day">
                    <th scope="row">{{ day }}</th><td>{{ value(detail.stock.raw_bars[day]?.[0], 4) }}</td>
                    <td>{{ value(detail.stock.raw_bars[day]?.[1], 4) }}</td><td>{{ value(detail.stock.raw_bars[day]?.[2], 4) }}</td>
                    <td>{{ value(detail.stock.raw_bars[day]?.[3], 4) }}</td><td>{{ value(detail.stock.adjusted_closes?.[index], 4) }}</td>
                    <td>{{ value(detail.stock.raw_bars[day]?.[4]) }}</td><td>{{ money(detail.stock.raw_bars[day]?.[5]) }}</td>
                  </tr></tbody>
                </table>
              </div>
            </details>
          </div>
          <p v-else-if="detail?.reason" class="context">{{ detail.reason }}</p>
        </template>
      </section>
    </div>
  </div>
</template>

<style scoped>
.impact-page { display: grid; gap: 16px; padding: clamp(16px, 2vw, 32px); width: 100%; min-width: 0; }
.impact-header, .section-heading, .evidence-links { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
h2, h3, p, dl, dd { margin: 0; }
h2 { font-size: 16px; }
h3 { font-size: 14px; margin-block: 12px; }
.view-nav { display: flex; flex-wrap: wrap; gap: 4px; padding: 3px; border: 1px solid var(--color-border); border-radius: 7px; }
.view-nav a { padding: 7px 12px; color: var(--color-text-secondary); border-radius: 4px; text-decoration: none; }
.view-nav a[aria-current="page"] { color: var(--color-primary); background: var(--color-primary-bg); }
.research-nav { display: flex; gap: 16px; border-block-end: 1px solid var(--color-border); }
.research-nav a { padding: 6px 2px; border-block-end: 2px solid transparent; color: var(--color-text-secondary); text-decoration: none; }
.research-nav a[aria-current="page"] { color: var(--color-primary); border-block-end-color: currentColor; }
.research-view { display: grid; min-inline-size: 0; gap: 16px; }
.panel { min-width: 0; padding: 16px; border: 1px solid var(--color-border); border-radius: 8px; background: var(--color-surface); }
.section-heading { justify-content: space-between; margin-bottom: 8px; }
.study-form { display: grid; gap: 12px; }
.factor-picker { min-inline-size: 0; margin: 0; padding: 8px 12px; border: 1px solid var(--color-border); border-radius: 6px; }
.factor-picker legend { padding-inline: 4px; color: var(--color-text-secondary); font-size: 13px; }
.catalog-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-block-end: 8px; }
.factor-groups { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 205px), 1fr)); gap: 12px; }
.factor-group h3 { margin-block: 4px; }
.factor-choice { display: flex; gap: 8px; align-items: center; min-block-size: 48px; padding-block: 4px; cursor: pointer; }
.factor-choice input { inline-size: 1rem; block-size: 1rem; min-height: 0; margin: 0; padding: 0; flex: none; accent-color: var(--color-primary); }
.factor-choice small { display: block; font-size: 11px; color: var(--color-text-secondary); }
.factor-choice span { color: var(--color-text); }
.toolbar { display: flex; flex-wrap: wrap; align-items: end; gap: 12px; }
.toolbar.inline { margin-block: 12px; }
.toolbar.inline .toolbar.inline { margin: 0; }
.report-filters { margin-block: 12px; }
.report-check { display: flex; align-items: center; gap: 6px; min-block-size: 36px; }
.report-check input { min-block-size: 0; accent-color: var(--color-primary); }
label { display: grid; gap: 5px; color: var(--color-text-secondary); font-size: 12px; }
select, input, button { min-height: 36px; padding: 6px 10px; border: 1px solid var(--color-border); border-radius: 5px; background: var(--color-surface-alt); color: var(--color-text); font: inherit; }
button { cursor: pointer; }
button.primary { border-color: transparent; background: var(--color-primary); color: #fff; font-weight: 600; }
button:disabled { opacity: .6; cursor: wait; }
.market-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 16px; align-items: start; }
.market-overview { grid-column: 1 / -1; }
.metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(112px, 1fr)); gap: 12px; margin-block: 16px; }
.metrics div { padding: 10px 12px; border-left: 2px solid var(--color-border); }
.metrics dt, .context, .sample-note, .evidence-links { color: var(--color-text-secondary); font-size: 12px; }
.metrics dd { margin-top: 5px; font-size: 19px; font-weight: 650; font-variant-numeric: tabular-nums; }
.metrics .up { color: var(--color-up); }
.metrics .down { color: var(--color-down); }
.context, .evidence-links { margin-block: 6px; }
.state { font-size: 12px; color: var(--color-text-secondary); }
.state[data-status="ready"] { color: var(--color-down); }
.state[data-status="partial"], .sample-note { color: var(--color-warning); }
.state[data-status="failed"], .error { color: var(--color-danger); }
a { color: var(--color-primary); }
.event-list { display: grid; max-height: 410px; overflow: auto; padding: 0; margin: 0; list-style: none; }
.event { padding-block: 9px; border-bottom: 1px solid var(--color-border); overflow-wrap: anywhere; }
.schedule-list .event { display: grid; gap: 3px; }
.event p { margin-block: 8px; }
.event time, .scan-list { color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.coverage-details { margin-top: 12px; }
.scan-list { max-height: 200px; overflow: auto; font-size: 12px; }
summary { cursor: pointer; }
.version { overflow-wrap: anywhere; }
.gap-list { display: flex; flex-wrap: wrap; gap: 8px 18px; list-style: none; padding: 0; color: var(--color-text-secondary); }
.table-window { overflow: auto; margin-block: 12px; }
table { width: 100%; border-collapse: collapse; white-space: nowrap; text-align: right; font-variant-numeric: tabular-nums; }
caption { text-align: start; padding-block-end: 6px; font-size: 14px; font-weight: 600; }
th, td { padding: 8px; border-bottom: 1px solid var(--color-border); }
th:first-child { text-align: left; }
thead th { color: var(--color-text-secondary); font-size: 12px; }
tbody th { font-weight: 500; }
.sample-note { display: block; }
.top-comparison { margin-block: 16px; }
@media (max-width: 840px) { .market-grid { grid-template-columns: minmax(0, 1fr); } }
</style>
