<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { getSectorRotationChanges, sectorRotationError, type RotationGroup, type RotationSignal,
  type RotationWindow, type SectorRotationChange, type SectorRotationChanges } from '@/api/sectorRotation'

const props = defineProps<{ date: string; group: RotationGroup; window: RotationWindow; version?: string; fundVersion?: string }>()
const id = useId()
const labels: Record<RotationSignal, string> = {
  strengthening: '新转强', continuing: '强势延续', cooling: '开始降温', divergence: '价资分歧',
}
const signals = Object.keys(labels) as RotationSignal[]
const filter = ref<RotationSignal | 'all'>('all')
const result = ref<SectorRotationChanges>()
const loading = ref(false)
const error = ref('')
const expanded = ref(false)
const selected = ref('')
const detail = ref<SectorRotationChange>()
const detailError = ref('')
let request = 0
let detailRequest = 0

const matches = computed(() => result.value?.rows.filter(row => filter.value === 'all' || row.signals.includes(filter.value)) ?? [])
const shown = computed(() => expanded.value ? matches.value : matches.value.slice(0, 4))
const filterUnverified = computed(() => {
  const coverage = result.value?.coverage
  return coverage && filter.value !== 'all' && (filter.value === 'divergence' ? !coverage.price_flow_pairs : !coverage.states_observed)
})
const number = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero' })

function format(value: number | null, unit: string): string {
  return value == null ? '待核验' : `${number.format(value)}${unit}`
}

function money(value: number | null): string {
  return format(value == null ? null : value / 1e8, ' 亿元')
}

function stateLength(row: SectorRotationChange): string {
  const value = row.state_streak
  if (!value.days || !value.since) return '起点待核验'
  return `${value.lower_bound ? '至少' : '持续'} ${value.days} 日 · ${value.lower_bound ? '最早核验' : '自'} ${value.since}`
}

function closeEvidence(): void {
  ++detailRequest
  selected.value = ''
  detail.value = undefined
  detailError.value = ''
}

async function load(): Promise<void> {
  const current = ++request
  closeEvidence()
  result.value = undefined
  loading.value = true
  error.value = ''
  try {
    const response = await getSectorRotationChanges({ date: props.date, group: props.group, window: props.window,
      version: props.version, fund_version: props.fundVersion })
    if (current !== request) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得日终轮动变化')
    if (response.data.trade_date !== props.date || response.data.group !== props.group || response.data.window !== props.window) {
      throw new Error('变化数据与当前榜单条件不一致。')
    }
    result.value = response.data
  } catch (cause) {
    if (current === request) error.value = sectorRotationError(cause, '日终轮动变化读取失败')
  } finally {
    if (current === request) loading.value = false
  }
}

async function toggleEvidence(row: SectorRotationChange): Promise<void> {
  const open = selected.value !== row.board_id
  closeEvidence()
  if (!open || !result.value) return
  selected.value = row.board_id
  const current = detailRequest
  const version = result.value.version
  const fundVersion = result.value.fund_version
  try {
    const response = await getSectorRotationChanges({ date: props.date, group: props.group, window: props.window,
      version: version ?? undefined, fund_version: fundVersion ?? undefined, board_id: row.board_id })
    if (current !== detailRequest) return
    const evidence = response.data?.rows[0]
    if (response.code !== 200 || evidence?.board_id !== row.board_id) {
      throw new Error(response.data?.reason || response.msg || '未取得该板块的核验证据')
    }
    if (response.data?.version !== version || response.data.fund_version !== fundVersion
        || response.data.trade_date !== props.date || response.data.window !== props.window || response.data.group !== props.group) {
      throw new Error('板块证据与当前榜单归档不一致，请刷新后重试。')
    }
    detail.value = evidence
  } catch (cause) {
    if (current === detailRequest) detailError.value = sectorRotationError(cause, '板块证据读取失败')
  }
}

watch(() => [props.date, props.group, props.window, props.version, props.fundVersion], () => { expanded.value = false; void load() }, { immediate: true })
watch(filter, () => { expanded.value = false; closeEvidence() })
onBeforeUnmount(() => { ++request; ++detailRequest })
</script>

<template>
  <section class="rotation-changes" :aria-labelledby="`${id}-heading`">
    <header class="changes-header">
      <h3 :id="`${id}-heading`">日终轮动变化</h3>
      <span>{{ date }} · 价资分歧按近 {{ window }} 个交易日</span>
    </header>
    <p v-if="loading" role="status">正在读取轮动变化…</p>
    <p v-else-if="error" role="alert">{{ error }} <button type="button" @click="load">重试</button></p>
    <template v-else-if="result">
      <p v-if="result.retrospective" class="changes-note">含事后归档</p>
      <p v-if="result.status === 'unavailable'" role="status">{{ result.reason }}</p>
      <template v-else>
        <fieldset class="signal-controls">
          <legend class="visually-hidden">轮动变化筛选</legend>
          <label class="signal-option"><input v-model="filter" type="radio" :name="id" value="all"> 全部 <small>{{ result.rows.length }}</small></label>
          <label v-for="signal in signals" :key="signal" class="signal-option">
            <input v-model="filter" type="radio" :name="id" :value="signal"> {{ labels[signal] }} <small>{{ result.counts[signal] }}</small>
          </label>
        </fieldset>
        <p v-if="result.coverage && result.status === 'partial'" class="changes-note">
          状态已核验 {{ result.coverage.states_observed }}/{{ result.coverage.board_count }} ·
          同窗价资已核验 {{ result.coverage.price_flow_pairs }}/{{ result.coverage.board_count }}
        </p>
        <p v-if="!matches.length" role="status">{{ filterUnverified ? '该筛选所需的证据待核验。' : '已核验范围内没有符合该筛选的板块。' }}</p>
        <ul v-else class="change-list">
          <li v-for="row in shown" :key="row.board_id" class="change-item">
            <div class="change-row">
              <div>
                <strong>{{ row.name }}</strong>
                <small class="changes-note">{{ row.signals.map(signal => labels[signal]).join(' · ') }}</small>
                <p>上次 {{ row.previous_state.label || '待核验' }} · 当前 {{ row.state_label || '待核验' }} · {{ stateLength(row) }}</p>
              </div>
              <div class="change-metrics">
                <span>涨跌幅 <strong>{{ format(row.return_pct, '%') }}</strong></span>
                <span>主力净额 <strong>{{ money(row.net_inflow_cny) }}</strong></span>
                <span v-if="row.participation.valid_count != null">上涨 <strong>{{ row.participation.up_count }}/{{ row.participation.valid_count }} 只</strong></span>
              </div>
              <button type="button" :aria-expanded="selected === row.board_id" :aria-controls="`${id}-${row.board_id}`"
                      @click="toggleEvidence(row)">{{ selected === row.board_id ? '收起证据' : '查看证据' }}</button>
            </div>
            <p class="changes-note">
              连续跑赢基准 {{ row.outperformance.days == null ? '待核验' : `${row.outperformance.lower_bound ? '至少 ' : ''}${row.outperformance.days} 日` }} ·
              近 {{ row.momentum.lookback_sessions }} 日进前 {{ row.momentum.rank_threshold }} 名 {{ row.momentum.appearances }} 次（已核验 {{ row.momentum.observed_sessions }} 日）
            </p>
            <div v-show="selected === row.board_id" :id="`${id}-${row.board_id}`" class="change-evidence">
              <template v-if="selected === row.board_id">
                <p v-if="detailError" role="alert">{{ detailError }}</p>
                <p v-else-if="!detail" role="status">正在核对板块证据…</p>
                <template v-else>
                  <p v-if="detail.participation.reason">成分证据 · {{ detail.participation.reason }}</p>
                  <p v-else>
                    有效成分 {{ detail.participation.valid_count }}/{{ detail.participation.candidate_count }} 只 · 涨/跌/平
                    {{ detail.participation.up_count }}/{{ detail.participation.down_count }}/{{ detail.participation.flat_count }} ·
                    收益中位数 {{ format(detail.participation.median_return_pct, '%') }}
                  </p>
                  <p v-if="detail.participation.top_contributors.length">
                    正收益贡献 <span v-for="item in detail.participation.top_contributors" :key="item.code" class="evidence-point">
                      <RouterLink :to="`/stock/${item.code}`">{{ item.code }}</RouterLink> {{ format(item.contribution_pp, ' 个百分点') }}
                    </span>
                  </p>
                  <p v-if="detail.participation.top3_turnover_pct != null">当日成交额前三成分占 {{ detail.participation.top3_turnover_pct.toFixed(2) }}%</p>
                  <p v-if="detail.fund_flow.observed_days">
                    近 {{ detail.fund_flow.lookback_days }} 日主力净流入 {{ detail.fund_flow.positive_days }} 日 · 已核验 {{ detail.fund_flow.observed_days }} 日
                  </p>
                  <p v-else>近 5 日主力净额待核验</p>
                  <ul v-if="detail.fund_flow.daily.length" class="fund-days" aria-label="逐日主力净额">
                    <li v-for="day in detail.fund_flow.daily" :key="day.trade_date">
                      <time :datetime="day.trade_date">{{ day.trade_date }}</time> <strong>{{ money(day.net_inflow_cny) }}</strong>
                    </li>
                  </ul>
                  <div class="evidence-meta">
                    <span>{{ result.version }}<template v-if="result.fund_version"> · {{ result.fund_version }}</template></span>
                    <span v-if="result.fund_scope">{{ result.fund_scope }}</span>
                    <RouterLink :to="detail.evidence_link">查看完整归档</RouterLink>
                  </div>
                </template>
              </template>
            </div>
          </li>
        </ul>
        <button v-if="matches.length > 4" type="button" :aria-expanded="expanded" @click="expanded = !expanded; closeEvidence()">
          {{ expanded ? '收起列表' : `显示全部 ${matches.length} 个板块` }}
        </button>
      </template>
    </template>
  </section>
</template>

<style scoped>
.rotation-changes { display: grid; gap: var(--space-2); min-inline-size: 0; }
.changes-header, .signal-controls, .change-row, .change-metrics, .fund-days, .evidence-meta {
  display: flex; align-items: baseline; flex-wrap: wrap; gap: var(--space-1) var(--space-4);
}
.changes-header { justify-content: space-between; }
.changes-header h3 { font-size: var(--text-lg); }
.changes-header span, .changes-note, .evidence-meta { color: var(--color-text-secondary); font-size: var(--text-sm); }
.signal-controls { padding: 0; margin: 0; border: 0; }
.signal-option { display: inline-flex; align-items: center; gap: var(--space-1); min-block-size: 2rem; cursor: pointer; }
.signal-option input { accent-color: var(--color-primary); }
.signal-option small { color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.change-list, .fund-days { list-style: none; margin: 0; padding: 0; }
.change-list { border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface); }
.change-item { padding: var(--space-2) var(--space-3); }
.change-item + .change-item { border-block-start: 1px solid var(--color-border-light); }
.change-row { justify-content: space-between; }
.change-row small, .evidence-point { margin-inline-start: var(--space-2); }
.change-row p { font-size: var(--text-sm); }
.change-metrics, .fund-days { font-variant-numeric: tabular-nums; font-size: var(--text-sm); }
.change-metrics span { white-space: nowrap; }
.change-evidence { padding-block-start: var(--space-2); margin-block-start: var(--space-2); border-block-start: 1px solid var(--color-border-light); }
.change-evidence > * + * { margin-block-start: var(--space-1); }
.rotation-changes button { justify-self: start; cursor: pointer; }
.visually-hidden { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
</style>
