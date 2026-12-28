<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  loadSelectionBoards, loadSelectionRanking, type RankedStock, type SelectionBoards,
  type SelectionFactor, type SelectionRanking, type SelectionRequest,
} from '@/api/impactFactors'

const props = defineProps<{ catalog: SelectionFactor[]; factor?: string; catalogError?: string }>()
const emit = defineEmits<{ retryCatalog: [] }>()
const overview = ref<SelectionBoards>()
const ranking = ref<SelectionRanking>()
const detail = ref<RankedStock>()
const loadingBoards = ref(false)
const rankingBusy = ref(false)
const boardError = ref('')
const rankError = ref('')
const outcomeRequest = ref('')
const boardIds = ref<string[]>([])
const factorKeys = ref<string[]>([])
const sampleLimit = ref(15)
const topLimit = ref(5)
let initialRun = false

const defaults = computed(() => props.catalog.filter((factor) => factor.selection_default).map((factor) => factor.key))
const referencePreset = computed(() => props.catalog.filter((factor) => factor.reference_preset).map((factor) => factor.key))
const definitions = computed(() => new Map(props.catalog.map((factor) => [factor.key, factor])))
const params = computed<SelectionRequest>(() => ({
  trade_date: overview.value?.trade_date || '',
  board_ids: (overview.value?.rows || []).filter((row) => boardIds.value.includes(row.board_id)).map((row) => row.board_id),
  factor_keys: props.catalog.filter((factor) => factorKeys.value.includes(factor.key)).map((factor) => factor.key),
  top_stocks: topLimit.value,
  sample_per_industry: sampleLimit.value,
}))
const requestKey = computed(() => JSON.stringify(params.value))
const canRank = computed(() => !loadingBoards.value && !rankingBusy.value
  && params.value.board_ids.length > 0 && params.value.factor_keys.length > 0
  && Number.isInteger(topLimit.value) && topLimit.value >= 1 && topLimit.value <= 20
  && Number.isInteger(sampleLimit.value) && sampleLimit.value >= 5 && sampleLimit.value <= 50)
const rankedWindow = computed(() => ranking.value?.factor_keys.includes('momentum_63d'))
const contributionScale = computed(() => Math.max(0.01, ...Object.values(detail.value?.contributions || {}).map(Math.abs)))
const gaps: Record<string, string> = {
  security_status: '名称或证券状态需核验', trading_history: '有效交易历史不足', no_trade: '当日无有效成交',
  sample_limit: '超过候选上限', price_window: '日线窗口缺项', factor_input: '个别因子缺项',
}

function firstBoards(): void {
  boardIds.value = (overview.value?.rows || []).slice(0, 3).map((row) => row.board_id)
}

function fmt(value: number | undefined, digits = 2, signed = false): string {
  if (value === undefined) return '—'
  return (signed && value > 0 ? '+' : '') + value.toFixed(digits)
}

function pct(value: number | undefined, signed = true): string {
  return value === undefined ? '—' : fmt(value * 100, 2, signed) + '%'
}

function rawValue(factor: string, value: number | undefined): string {
  if (value === undefined) return '—'
  const unit = definitions.value.get(factor)?.unit
  if (unit === 'ratio') return pct(value)
  if (unit === 'times') return fmt(value, 2) + ' 倍'
  if (unit === 'cny') return fmt(value / 1e8) + ' 亿'
  return fmt(value, 3)
}

function polarity(value: number): string {
  return value > 0 ? 'positive' : value < 0 ? 'negative' : ''
}

function message(error: unknown, description: string): string {
  const failure = error as { response?: { data?: { msg?: string } } }
  return failure?.response?.data?.msg || description
}

async function refreshBoards(): Promise<void> {
  if (loadingBoards.value || rankingBusy.value) return
  loadingBoards.value = true
  boardError.value = ''
  try {
    const response = await loadSelectionBoards()
    if (response.code !== 200 || !response.data) throw new Error(response.msg)
    const previousDay = overview.value?.trade_date
    overview.value = response.data
    if (previousDay !== overview.value.trade_date) firstBoards()
    else boardIds.value = boardIds.value.filter((id) => overview.value?.rows.some((row) => row.board_id === id))
  } catch (error) {
    boardError.value = message(error, '行业榜单读取失败，请重试')
  } finally {
    loadingBoards.value = false
  }
}

async function calculateRanking(): Promise<void> {
  if (!canRank.value) return
  const requested = params.value
  const signature = requestKey.value
  rankingBusy.value = true
  rankError.value = ''
  try {
    const response = await loadSelectionRanking(requested)
    if (response.code !== 200 || !response.data) throw new Error(response.msg)
    ranking.value = response.data
    outcomeRequest.value = signature
    detail.value = undefined
  } catch (error) {
    rankError.value = message(error, '选股排序失败，请重新读取行业榜单后重试')
  } finally {
    rankingBusy.value = false
  }
}

watch([() => props.catalog, () => props.factor], () => {
  factorKeys.value = props.factor && definitions.value.has(props.factor) ? [props.factor] : [...defaults.value]
}, { immediate: true })
watch(canRank, (ready) => {
  if (ready && !initialRun && (props.factor || defaults.value.length)) {
    initialRun = true
    void calculateRanking()
  }
})
onMounted(() => void refreshBoards())
</script>

<template>
  <div class="selection-workspace">
    <header class="workspace-header">
      <div>
        <h2>强势行业选股</h2>
        <p v-if="overview" class="context">
          通达信日线 · <time :datetime="overview.trade_date">{{ overview.trade_date }}</time>
          · {{ overview.ranked_industries }} / {{ overview.total_industries }} 个行业可排名
        </p>
        <p v-else class="context">使用最近已收盘的通达信日线</p>
      </div>
      <button type="button" :disabled="loadingBoards || rankingBusy" @click="refreshBoards">更新行业榜单</button>
    </header>

    <div class="selection-grid">
      <section class="surface board-panel" aria-labelledby="selection-board-heading" :aria-busy="loadingBoards">
        <header class="panel-header">
          <div>
            <h3 id="selection-board-heading">行业强度</h3>
            <p class="context">已选 {{ boardIds.length }} 个行业 · 60 日强度相对全行业等权</p>
          </div>
          <button v-if="overview?.rows.length" class="text-button" type="button" :disabled="rankingBusy" @click="firstBoards">选前 3 个</button>
        </header>
        <p v-if="boardError" class="notice error" role="alert">{{ boardError }}</p>
        <p v-if="loadingBoards && !overview" class="notice" role="status">正在计算行业强度…</p>
        <p v-else-if="overview && !overview.rows.length" class="notice" role="status">{{ overview.reason }}</p>
        <div v-else-if="overview" class="table-scroll board-scroll" tabindex="0" role="region" aria-labelledby="selection-board-heading">
          <table>
            <thead><tr>
              <th scope="col">行业</th><th scope="col">综合分</th><th scope="col">21 日动量</th>
              <th scope="col">60 日强度</th><th scope="col">成交额比</th><th scope="col">趋势相位</th>
            </tr></thead>
            <tbody>
              <tr v-for="row in overview.rows" :key="row.board_id" :class="{ chosen: boardIds.includes(row.board_id) }">
                <th scope="row">
                  <label class="board-choice" :title="row.members + ' 只成分股，最低日覆盖 ' + pct(row.coverage, false)">
                    <input v-model="boardIds" type="checkbox" :value="row.board_id" :aria-label="'选择' + row.name"
                      :disabled="rankingBusy || (boardIds.length >= 10 && !boardIds.includes(row.board_id))">
                    <span class="row-rank">{{ row.rank }}</span><span>{{ row.name }}</span>
                  </label>
                </th>
                <td class="score">{{ fmt(row.score, 2, true) }}</td>
                <td :class="polarity(row.momentum_21d)">{{ pct(row.momentum_21d) }}</td>
                <td :class="polarity(row.relative_60d)">{{ pct(row.relative_60d) }}</td>
                <td>{{ fmt(row.amount_ratio_5_60d) }} 倍</td>
                <td class="phase">{{ row.phase }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <form class="surface settings-panel" aria-labelledby="selection-settings" @submit.prevent="calculateRanking">
        <header class="panel-header">
          <h3 id="selection-settings">选股设置</h3>
          <RouterLink :to="{ query: { view: 'catalog' } }">浏览因子库</RouterLink>
        </header>
        <div class="settings-fields">
          <label>每行业候选上限<input v-model.number="sampleLimit" type="number" min="5" max="50" required :disabled="rankingBusy"></label>
          <label>展示条数<input v-model.number="topLimit" type="number" min="1" max="20" required :disabled="rankingBusy"></label>
        </div>
        <p class="context">每行业按证券代码选样，所选因子做行业中性化后等权计分。</p>
        <p v-if="catalogError" class="error" role="alert">
          {{ catalogError }} <button type="button" class="text-button" @click="emit('retryCatalog')">重新读取</button>
        </p>
        <div v-if="catalog.length" class="preset-actions">
          <button v-if="referencePreset.length" type="button" class="text-button" :disabled="rankingBusy"
            @click="factorKeys = [...referencePreset]">应用十因子预设</button>
          <button v-if="factorKeys.length" type="button" class="text-button" :disabled="rankingBusy"
            @click="factorKeys = [...defaults]">{{ defaults.length ? '恢复默认' : '清空因子' }}</button>
        </div>
        <details v-if="catalog.length" class="factor-settings">
          <summary>因子组合<span>{{ factorKeys.length }} 项</span></summary>
          <div class="factor-options">
            <label v-for="factor in catalog" :key="factor.key">
              <input v-model="factorKeys" type="checkbox" :value="factor.key" :disabled="rankingBusy">
              {{ factor.name }}
            </label>
          </div>
        </details>
        <p v-else-if="!catalogError" class="context" role="status">正在读取因子目录…</p>
        <button type="submit" class="primary" :disabled="!canRank">{{ rankingBusy ? '计算中…' : '运行选股' }}</button>
      </form>
    </div>

    <section class="surface results-panel" aria-labelledby="selection-ranks" :aria-busy="rankingBusy">
      <header class="panel-header">
        <div>
          <h3 id="selection-ranks">个股排名</h3>
          <p v-if="ranking" class="context">
            {{ ranking.trade_date }} · {{ ranking.complete_count }} / {{ ranking.candidate_count }} 只因子齐全
            · {{ ranking.factor_keys.length }} 项因子
          </p>
        </div>
        <span v-if="ranking && outcomeRequest !== requestKey" class="pending" role="status">参数有变更，当前为上一次结果</span>
      </header>
      <p v-if="rankError" class="notice error" role="alert">{{ rankError }}</p>
      <p v-if="rankingBusy && !ranking" class="notice" role="status">正在读取候选股日线并计算排名…</p>
      <p v-else-if="!ranking && !rankError" class="notice">选择行业和因子后运行选股，即可查看股票排名。</p>
      <p v-else-if="ranking?.reason" class="notice" role="status">{{ ranking.reason }}</p>
      <div v-if="ranking?.rows.length" class="table-scroll stock-scroll" tabindex="0" role="region" aria-labelledby="selection-ranks">
        <table>
          <thead><tr>
            <th scope="col">证券</th><th scope="col">行业</th><th scope="col">综合分</th>
            <th v-if="rankedWindow" scope="col">63 日动量</th><th scope="col">因子贡献</th>
          </tr></thead>
          <tbody>
            <tr v-for="stock in ranking.rows" :key="stock.code" :class="{ chosen: detail?.code === stock.code }">
              <th scope="row">
                <span class="stock-name">
                  <span class="row-rank">{{ stock.rank }}</span>
                  <RouterLink :to="{ name: 'stock-detail', params: { code: stock.code } }">{{ stock.name }}</RouterLink>
                  <small>{{ stock.code }}</small>
                </span>
              </th>
              <td>{{ stock.industry }}</td>
              <td class="score" :class="polarity(stock.score)">{{ fmt(stock.score, 4, true) }}</td>
              <td v-if="rankedWindow">{{ pct(stock.raw_factors.momentum_63d) }}</td>
              <td>
                <button type="button" class="text-button" :aria-label="'查看' + stock.name + '的因子贡献'"
                  :aria-expanded="detail?.code === stock.code" aria-controls="selection-contributions"
                  @click="detail = detail?.code === stock.code ? undefined : stock">查看分项</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <details v-if="ranking" class="coverage">
        <summary>候选池与缺口</summary>
        <p class="context">价格窗 {{ ranking.window_start }} 至 {{ ranking.trade_date }}</p>
        <ul>
          <li v-for="(count, name) in ranking.candidates_by_industry" :key="name">{{ name }} {{ count }} 只</li>
          <li v-for="(count, reason) in ranking.exclusions" :key="reason">{{ gaps[reason] }} {{ count }} 只</li>
        </ul>
      </details>
      <div v-if="detail" id="selection-contributions" class="contributions" tabindex="-1">
        <header class="panel-header">
          <div>
            <h4>{{ detail.name }} · 因子贡献</h4>
            <p class="context">各项贡献相加得到综合分 {{ fmt(detail.score, 4, true) }}</p>
          </div>
          <button type="button" class="text-button" @click="detail = undefined">收起分项</button>
        </header>
        <div class="table-scroll" tabindex="0" role="region" aria-label="单股因子贡献">
          <table>
            <thead><tr><th scope="col">因子</th><th scope="col">原值</th><th scope="col">等权贡献</th></tr></thead>
            <tbody>
              <tr v-for="(contribution, key) in detail.contributions" :key="key">
                <th scope="row">{{ definitions.get(key)?.name || key }}</th>
                <td>{{ rawValue(key, detail.raw_factors[key]) }}</td>
                <td :class="polarity(contribution)">
                  <span class="contribution-value">
                    <span class="contribution-track" aria-hidden="true">
                      <span :style="{ inlineSize: Math.abs(contribution) / contributionScale * 50 + '%' }"></span>
                    </span>
                    {{ fmt(contribution, 4, true) }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.selection-workspace { display: grid; gap: 16px; min-inline-size: 0; container-type: inline-size; }
.workspace-header, .panel-header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px 12px; }
.workspace-header { align-items: end; }
h2, h3, h4, p { margin: 0; }
h2 { font-size: 22px; font-weight: 650; }
h3, h4 { font-size: var(--text-lg); font-weight: 650; }
.context { margin-block-start: 4px; color: var(--color-text-secondary); font-size: var(--text-sm); }
.selection-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(230px, 280px); align-items: start; gap: 16px; }
.surface { min-inline-size: 0; overflow: hidden; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface); }
.panel-header { padding: 14px 16px 12px; }
.settings-panel { display: grid; gap: 12px; padding: 14px 16px 16px; }
.settings-panel .panel-header { padding: 0; }
.settings-panel a { font-size: var(--text-sm); }
.settings-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.settings-fields label { display: grid; gap: 4px; color: var(--color-text-secondary); font-size: var(--text-sm); }
.settings-fields input, button { min-block-size: 34px; padding: 5px 10px; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); color: var(--color-text); font: inherit; }
.settings-fields input { min-inline-size: 0; }
button { cursor: pointer; }
button:hover:not(:disabled) { background: var(--color-surface-hover); }
button:disabled { cursor: default; opacity: .6; }
button.primary { background: var(--color-primary-hover); border-color: var(--color-primary-hover); color: #fff; font-weight: 600; }
button.primary:hover:not(:disabled) { background: var(--color-primary-active); }
button.text-button { padding-inline: 4px; background: transparent; border-color: transparent; color: var(--color-primary-hover); white-space: nowrap; }
a { color: var(--color-primary-hover); text-underline-offset: .18em; }
input[type="checkbox"] { accent-color: var(--color-primary); margin: 0; flex: none; inline-size: 16px; block-size: 16px; }
button:focus-visible, a:focus-visible, input:focus-visible, summary:focus-visible, .table-scroll:focus-visible { outline: 2px solid var(--color-primary-hover); outline-offset: 2px; }
.factor-settings { border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 8px 10px; }
summary { cursor: pointer; font-weight: 550; }
.factor-settings summary span { float: inline-end; color: var(--color-text-secondary); }
.factor-options { display: grid; gap: 5px; max-block-size: 190px; overflow: auto; padding: 3px; }
.factor-options label { display: flex; align-items: center; gap: 8px; min-block-size: 28px; cursor: pointer; }
.preset-actions { display: flex; flex-wrap: wrap; gap: 4px 10px; }
.table-scroll { overflow: auto; max-inline-size: 100%; }
.board-scroll { max-block-size: 220px; }
.stock-scroll { max-block-size: 370px; }
table { inline-size: 100%; border-collapse: separate; border-spacing: 0; font-variant-numeric: tabular-nums; white-space: nowrap; }
thead { position: sticky; inset-block-start: 0; z-index: 2; background: var(--color-surface-alt); }
th, td { padding: 6px 11px; text-align: end; border-block-end: 1px solid var(--color-border-light); }
thead th { color: var(--color-text-secondary); font-size: var(--text-sm); }
th:first-child { text-align: start; }
tbody th { position: sticky; inset-inline-start: 0; z-index: 1; background: var(--color-surface); font-weight: 500; }
tbody tr.chosen > * { background: color-mix(in srgb, var(--color-primary) 7%, var(--color-surface)); }
tbody tr:hover:not(.chosen) > * { background: var(--color-surface-hover); }
.board-choice, .stock-name { display: flex; align-items: center; gap: 7px; min-block-size: 28px; }
.board-choice { cursor: pointer; }
.row-rank { min-inline-size: 2ch; color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.score { font-weight: 650; }
.phase, .stock-name small { color: var(--color-text-secondary); }
.positive { color: var(--color-up); }
.negative { color: var(--color-down); }
.error { color: var(--color-danger); }
.pending { color: var(--color-warning); }
.notice { padding: 10px 16px 16px; color: var(--color-text-secondary); }
.notice.error { color: var(--color-danger); }
.coverage { padding: 12px 16px; }
.coverage ul { display: flex; flex-wrap: wrap; gap: 8px 18px; list-style: none; margin: 8px 0 0; padding: 0; color: var(--color-text-secondary); }
.contributions { border-block-start: 1px solid var(--color-border); }
.contribution-value { display: inline-flex; justify-content: end; align-items: center; gap: 10px; min-inline-size: 18ch; }
.contribution-track { display: block; position: relative; inline-size: 90px; block-size: 7px; background: var(--color-surface-hover); }
.contribution-track::before { content: ''; position: absolute; inset: 0 50%; border-inline-start: 1px solid var(--color-text-muted); }
.contribution-track span { position: absolute; inset-inline-start: 50%; block-size: 100%; background: currentColor; }
.negative .contribution-track span { inset-inline: auto 50%; }
@container (width < 780px) {
  .selection-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
