<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter, type LocationQueryRaw } from 'vue-router'
import { loadFactorRegimes, type KnownRegime, type RegimeMetric, type RegimeStudy } from '@/api/factorRegimes'

const route = useRoute()
const router = useRouter()
const report = ref<RegimeStudy>()
const error = ref('')
const loading = ref(true)
const reload = ref(0)
const showSegments = ref(false)
const groupHeading = ref<HTMLElement>()
const buckets: KnownRegime[] = ['up', 'flat', 'down']
const names = { up: '上涨', flat: '横盘', down: '下跌', unknown: '指数缺证' }
const directions = { reverse: '反向', positive: '正向', mixed: '不一致或为零', unavailable: '无法判定' }
const cohortNames: Record<string, string> = {
  baseline: '原样本', extremes_only: '原样本仅两日', baseline_without_extremes: '原样本剔除两日',
  additional: '新增样本', '': '合并样本', combined_without_extremes: '合并样本剔除两日',
}
const patterns = { reproduced: '复现', not_reproduced: '未复现', unavailable: '无法判定' }
const focus = ['reversal_5d', 'average_amount_20d']
const query = (key: string) => typeof route.query[key] === 'string' ? route.query[key] as string : ''
const bucket = computed(() => query('regime') || 'up')
const factor = computed(() => query('factor') || 'reversal_5d')
const holding = computed(() => query('holding_days') || '5')
const segment = computed(() => query('segment'))
const rows = computed(() => report.value?.metrics.filter(row => row.regime === bucket.value) || [])
const selected = computed(() => rows.value.find(row => row.factor_key === factor.value))
const coverage = computed(() => {
  const counts = { up: 0, flat: 0, down: 0, unknown: 0 }
  for (const day of report.value?.signals || []) counts[day.regime]++
  return counts
})
const evidence = computed(() => report.value?.signals.filter(day => day.regime === bucket.value || day.regime === 'unknown') || [])
const reconstructed = computed(() => report.value?.signals.filter(day => day.knowledge === 'historical_reconstruction').length)
const name = (key: string) => report.value?.factors.find(item => item.key === key)?.name || key
const comparison = computed(() => report.value?.downturn_comparison)
const comparisonRows = computed(() => comparison.value?.rows.filter(row => showSegments.value || !comparison.value?.added_runs.includes(row.scope)))
const reversalSummary = computed(() => {
  const study = comparison.value
  if (!study) return ''
  const direction = (scope: string) => study.rows.find(row => row.scope === scope)?.reversal[holding.value].direction
  const before = direction('baseline'), after = direction('baseline_without_extremes')
  if (!before || !after) return ''
  const counts = { positive: 0, reverse: 0, mixed: 0, unavailable: 0 }
  for (const row of study.rows) {
    if (study.added_runs.includes(row.scope)) counts[row.reversal[holding.value].direction]++
  }
  const parts = (Object.keys(counts) as (keyof typeof counts)[])
    .filter(key => counts[key]).map(key => `${counts[key]} 段${directions[key]}`)
  return `5 日反转持有 ${holding.value} 日时，原样本${directions[before]}，剔除两日后${directions[after]}。新增样本中，${parts.join('、')}。`
})
function scopeName(scope: string) {
  const sample = report.value?.segments.find(s => s.run_id === scope)
  return sample ? sample.split + ' 至 ' + sample.end : cohortNames[scope]
}
const focusRows = computed(() => buckets.map(regime => ({
  regime, cells: focus.map(key => ({ key, metric: report.value?.metrics.find(row => row.regime === regime && row.factor_key === key) })),
})))
const sign = (n: number | null | undefined, scale = 1, digits = 4) =>
  n == null ? '—' : (n > 0 ? '+' : '') + (n * scale).toFixed(digits)
const percent = (n: number | null) => n == null ? '—' : sign(n, 100, 2) + '%'
const quantity = (n: number) => n.toLocaleString('zh-CN')
const timeText = (stamp: string | null) => stamp ? stamp.replace('T', ' ').slice(0, 19) : '缺证'
function queryWith(changes: LocationQueryRaw): LocationQueryRaw {
  return { ...route.query, study_id: report.value?.study_id || query('study_id') || undefined,
    holding_days: holding.value, regime: bucket.value, factor: factor.value, ...changes }
}
function change(key: string, event: Event) {
  void router.push({ query: queryWith({ [key]: (event.target as HTMLSelectElement).value || undefined }) })
}
async function showGroups(key: string, regime: KnownRegime) {
  await router.push({ query: queryWith({ factor: key, regime }) })
  await nextTick()
  groupHeading.value?.focus()
}
function smallSample(row: RegimeMetric) {
  return Math.min(row.ic_days, row.spread_days) < 20
}
watch([() => query('study_id'), segment, holding, reload], async ([id, scope, h], _prev, onCleanup) => {
  if (report.value && !error.value && report.value.study_id === id && report.value.segment === scope && String(report.value.holding_days) === h) {
    loading.value = false
    return
  }
  let current = true
  onCleanup(() => { current = false })
  loading.value = true
  error.value = ''
  if (report.value?.study_id !== id) report.value = undefined
  try {
    const response = await loadFactorRegimes(id, scope, h)
    if (!current) return
    if (response.code !== 200) throw new Error(response.msg || '行情适用性读取失败')
    report.value = response.data?.status === 'ready' ? response.data : undefined
    if (report.value && (!id || !query('holding_days') || !query('regime') || !query('factor'))) {
      void router.replace({ query: queryWith({ study_id: report.value.study_id }), hash: route.hash })
    }
  } catch (err) {
    const failure = err as { response?: { data?: { msg?: string } }; message?: string }
    if (current) error.value = failure.response?.data?.msg || failure.message || '行情适用性读取失败'
  } finally {
    if (current) loading.value = false
  }
}, { immediate: true })
</script>

<template>
  <section class="regimes" aria-labelledby="regime-title" :aria-busy="loading">
    <div class="panel">
      <header><h2 id="regime-title">因子的行情适用性</h2><span v-if="report && !loading && !error" class="context">样本外 · {{ report.signals.length }} 个信号日</span></header>
      <p class="context">按沪深 300 截至信号日收盘的 20 日涨跌分类。达到 +3% 为上涨，达到 −3% 为下跌，其间为横盘。</p>
      <p v-if="report?.latest_study_id && report.latest_study_id !== report.study_id" class="context">
        当前为固定归档。<RouterLink aria-label="打开最新行情适用性归档" :to="{ query: { view: 'research', study: 'regimes',
          study_id: report.latest_study_id, regime: 'down', holding_days: holding, factor } }">打开最新复验</RouterLink>
      </p>
      <div v-if="report" class="filters">
          <label>样本段<select name="segment" :value="segment" @change="change('segment', $event)">
            <option value="">{{ comparison ? '合并样本' : '全部' }} {{ report.segments.length }} 段</option>
            <optgroup v-if="comparison" label="复验样本">
              <option v-for="s in comparison.rows.filter(r => r.scope && !comparison?.added_runs.includes(r.scope))"
                      :key="s.scope" :value="s.scope">{{ scopeName(s.scope) }}</option>
            </optgroup>
            <option v-for="s in report.segments" :key="s.run_id" :value="s.run_id">{{ s.split }} 至 {{ s.end }}</option>
          </select></label>
          <label>持有期<select name="holding_days" :value="holding" @change="change('holding_days', $event)">
            <option v-for="h in [1, 5, 10]" :key="h" :value="h">{{ h }} 个交易日</option>
          </select></label>
      </div>
      <p v-if="loading" role="status">正在读取冻结报告…</p>
      <p v-else-if="error" role="alert">{{ error }} <button type="button" @click="reload++">重试</button></p>
      <p v-else-if="!report" role="status">暂无行情适用性归档</p>
      <template v-else>
        <section v-if="comparison" class="comparison" aria-labelledby="downturn-comparison-title">
          <header><h3 id="downturn-comparison-title">下跌档扩样复验</h3>
            <RouterLink aria-label="只查看原归档" :to="{ query: { view: 'research', study: 'regimes', study_id: comparison.baseline_study,
              regime: 'down', holding_days: holding, factor } }">查看原归档</RouterLink>
          </header>
          <p class="context">剔除日为 {{ comparison.excluded_dates.join('、') }}。每格依次为 Rank IC 和最高组减最低组的收益差（百分点）。新增区间由指数下跌日数预先选定。</p>
          <p v-if="reversalSummary">{{ reversalSummary }}</p>
          <p>成交额在 <strong>{{ comparison.matching_segments }} / {{ comparison.tested_segments }}</strong> 个可判定的新段中复现「5 日正向、10 日反向」。两期限仅比较共同有效的下跌信号日。</p>
          <label class="segment-toggle"><input v-model="showSegments" type="checkbox">同时列出各新增样本段</label>
          <div class="table-wrap" tabindex="0" role="region" aria-label="下跌样本的极端日与持有期对照"><table>
            <thead><tr><th scope="col">样本 · 查看 17 项</th><th scope="col">下跌日</th><th scope="col">5 日反转 · 持有 {{ holding }} 日</th>
              <th scope="col">成交额 · 持有 5 日</th><th scope="col">成交额 · 持有 10 日</th><th scope="col">共同有效日</th><th scope="col">5 正向 → 10 反向</th></tr></thead>
            <tbody><tr v-for="r in comparisonRows" :key="r.scope" :class="{ selected: r.scope === segment }">
              <th scope="row"><RouterLink :data-cohort="r.scope" :to="{ query: queryWith({ segment: r.scope || undefined, regime: 'down' }) }">{{ scopeName(r.scope) }}</RouterLink></th>
              <td>{{ r.down_days }}</td><td>{{ sign(r.reversal[holding].ic_mean) }} / {{ sign(r.reversal[holding].spread, 100, 3) }} <small>{{ directions[r.reversal[holding].direction] }}</small></td>
              <td>{{ sign(r.amount['5'].ic_mean) }} / {{ sign(r.amount['5'].spread, 100, 3) }}</td><td>{{ sign(r.amount['10'].ic_mean) }} / {{ sign(r.amount['10'].spread, 100, 3) }}</td>
              <td>{{ r.common_days }}</td><td>{{ patterns[r.turnover_pattern] }}</td></tr></tbody>
          </table></div>
        </section>
        <h3>两项重点因子</h3>
        <p class="context">每格依次列 Rank IC 均值、最高组减最低组的收益差（百分点）。两者同负时标为反向。点击数值可查五组收益。</p>
        <div class="table-wrap" role="region" tabindex="0" aria-label="重点因子跨行情对照">
          <table><thead><tr><th scope="col">信号日行情</th><th scope="col">样本日数</th><th v-for="key in focus" :key="key" scope="col">{{ name(key) }}</th></tr></thead>
            <tbody><tr v-for="r in focusRows" :key="r.regime"><th scope="row">{{ names[r.regime] }}</th><td>{{ coverage[r.regime] }} <small v-if="coverage[r.regime] > 0 && coverage[r.regime] < 20">样本有限</small></td>
              <td v-for="cell in r.cells" :key="cell.key">
                <button v-if="cell.metric" type="button" class="metric-link"
                  :aria-label="names[r.regime] + '，' + name(cell.key) + '五分组，Rank IC ' + sign(cell.metric.ic_mean) + '，组差 ' + sign(cell.metric.spread, 100, 3) + ' 个百分点，' + directions[cell.metric.direction]"
                  @click="showGroups(cell.key, r.regime)">
                  {{ sign(cell.metric.ic_mean) }} / {{ sign(cell.metric.spread, 100, 3) }}
                  <span :class="{ reverse: cell.metric.direction === 'reverse' }">{{ directions[cell.metric.direction] }}</span>
                </button><span v-else>—</span>
              </td></tr></tbody>
          </table>
        </div>
        <details><summary>分段反向记录（{{ report.reversals.length }}）</summary>
          <p v-if="!report.reversals.length">本范围没有两项指标同负的记录。</p>
          <template v-else>
            <p class="context">日期为该样本段内同档信号的首末日，中间可能有其他行情。打开日期可查看该段的五组收益。</p>
            <div class="table-wrap" tabindex="0" role="region" aria-label="重点因子分段反向记录"><table>
              <thead><tr><th scope="col">因子</th><th scope="col">行情</th><th scope="col">首末信号日</th><th scope="col">IC / 组差有效日</th><th scope="col">Rank IC</th><th scope="col">组差（百分点）</th></tr></thead>
              <tbody><tr v-for="r in report.reversals" :key="r.run_id + r.regime + r.factor_key"><th scope="row">{{ name(r.factor_key) }}</th><td>{{ names[r.regime] }}</td>
                <td><RouterLink :to="{ query: queryWith({ segment: r.run_id, factor: r.factor_key, regime: r.regime }) }">{{ r.first }} 至 {{ r.last }}</RouterLink></td>
                <td>{{ r.ic_days }} / {{ r.spread_days }}</td><td>{{ sign(r.ic_mean) }}</td><td>{{ sign(r.spread, 100, 3) }}</td></tr></tbody>
            </table></div>
          </template>
        </details>
      </template>
    </div>
    <template v-if="report && !loading && !error">
      <div class="panel">
        <header><h3>{{ report.factors.length }} 项因子比较</h3>
          <label>信号日行情<select name="regime" :value="bucket" @change="change('regime', $event)">
            <option v-for="b in buckets" :key="b" :value="b">{{ names[b] }}（{{ coverage[b] }} 日）</option>
          </select></label>
        </header>
        <p class="context">IC 和收益分别按有效信号日等权。股次按股票与日期计，同一股票可出现多次。<template v-if="report.holding_days > 1">本期限在样本段内有重叠收益窗口。</template></p>
        <div class="table-wrap" tabindex="0" role="region" aria-label="全因子样本外指标"><table>
          <thead><tr><th scope="col">因子 · 查看分组</th><th scope="col">Rank IC</th><th scope="col">组差（百分点）</th><th scope="col">方向</th><th scope="col">IC / 组差有效日</th><th scope="col">有效配对（股次）</th></tr></thead>
          <tbody><tr v-for="r in rows" :key="r.factor_key" :class="{ selected: r.factor_key === factor }">
            <th scope="row"><button type="button" @click="showGroups(r.factor_key, r.regime)">{{ name(r.factor_key) }}</button></th>
            <td>{{ sign(r.ic_mean) }}</td><td>{{ sign(r.spread, 100, 3) }}</td>
            <td :class="{ reverse: r.direction === 'reverse' }">{{ directions[r.direction] }}</td>
            <td>{{ r.ic_days }} / {{ r.spread_days }} <small v-if="smallSample(r)">样本有限</small></td><td>{{ quantity(r.paired) }}</td>
          </tr></tbody>
        </table></div>
        <p v-if="!rows.length" role="status">当前行情没有可展示的因子指标。</p>
      </div>
      <div class="panel">
        <h3 ref="groupHeading" tabindex="-1">{{ name(factor) }} · 五分组收益</h3>
        <p v-if="!selected" role="status">当前行情缺少这项因子的分组证据。</p>
        <template v-else>
          <p class="context">{{ names[selected.regime] }} · 持有 {{ report.holding_days }} 日。第 1 组因子得分最低，第 5 组最高。组别由信号日截面固定。</p>
          <div class="table-wrap" tabindex="0" role="region" aria-label="五分组收益与样本数"><table>
            <thead><tr><th scope="col">分组</th><th scope="col">平均收益</th><th scope="col">分配股次</th><th scope="col">有效收益股次</th><th scope="col">有效日数</th></tr></thead>
            <tbody><tr v-for="g in selected.groups" :key="g.group"><th scope="row">第 {{ g.group }} 组</th><td>{{ percent(g.return) }}</td>
              <td>{{ quantity(g.assigned) }}</td><td>{{ quantity(g.count) }}</td><td>{{ g.days }}</td></tr></tbody>
          </table></div>
        </template>
        <details><summary>信号日分类依据和原报告</summary>
          <p class="context">{{ report.index_source }} · 本次范围历史重建 {{ reconstructed }} 日 · 指数缺证 {{ coverage.unknown }} 日。历史重建采用当日已收盘的指数，保留实际入库时间。</p>
          <p class="context version">冻结版本 <code>{{ report.study_id }}</code></p>
          <div class="table-wrap" tabindex="0" role="region" aria-label="逐日指数和原研究报告"><table>
            <thead><tr><th scope="col">信号日 / 原报告</th><th scope="col">行情</th><th scope="col">T−20 日期 / 收盘</th><th scope="col">T 收盘</th><th scope="col">20 日涨跌</th><th scope="col">两端入库时间（北京）</th><th scope="col">收益标签</th></tr></thead>
            <tbody><tr v-for="d in evidence" :key="d.signal_date"><th scope="row"><RouterLink data-signal :to="{ path: '/impact-factors', query: { view: 'research', run_id: d.run_id, signal_date: d.signal_date } }">{{ d.signal_date }}</RouterLink></th>
              <td>{{ names[d.regime] }}</td><td>{{ d.base_date }} / {{ d.base_close?.toFixed(2) ?? '—' }}</td><td>{{ d.close?.toFixed(2) ?? '—' }}</td>
              <td>{{ percent(d.return_20d) }}</td><td>{{ timeText(d.base_available_at) }} / {{ timeText(d.available_at) }}</td><td>{{ d.eligible ? '已成熟' : '未纳入' }}</td></tr></tbody>
          </table></div>
        </details>
      </div>
    </template>
  </section>
</template>

<style scoped>
@import './closeFactors.css';
.regimes { display: grid; gap: 14px; min-inline-size: 0; }
.panel { min-inline-size: 0; padding: 16px; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-lg); }
header, .filters { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 16px; }
header { justify-content: space-between; }
h2 { font-size: 20px; font-weight: 650; }
h3 { margin: 0; font-size: 16px; }
.filters { margin-block: 14px; }
.comparison { margin-block: 12px 18px; padding-block-end: 12px; border-block-end: 1px solid var(--color-border-light); }
.segment-toggle { min-block-size: 30px; }
.segment-toggle input { accent-color: var(--color-primary); }
label { display: inline-flex; align-items: center; gap: 8px; font-size: var(--text-sm); color: var(--color-text-secondary); }
select { max-inline-size: 100%; min-block-size: 34px; padding-inline: 8px; background: var(--color-surface); color: var(--color-text); border: 1px solid var(--color-border); border-radius: var(--radius-md); font: inherit; }
button { padding-inline: 0; text-align: inherit; }
.metric-link { display: inline-flex; flex-wrap: wrap; align-items: baseline; justify-content: end; gap: 6px; }
.metric-link span, small { font-size: var(--text-xs, 12px); }
.reverse { color: var(--color-warning); font-weight: 600; }
.selected { background: var(--color-surface-alt); }
.table-wrap { margin-block: 8px; }
thead th:not(:first-child), tbody td { text-align: end; }
details { margin-block-start: 10px; }
.version { overflow-wrap: anywhere; }
select:focus-visible, h3:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
</style>
