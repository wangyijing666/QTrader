<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter, type LocationQueryRaw } from 'vue-router'
import {
  getSectorRotation, getSectorRotationMatrix, rotationWindows, sectorRotationError,
  type RotationDirection, type RotationGroup, type SectorMomentum, type SectorMomentumPoint, type SectorRankPoint,
  type SectorRotationColumn, type SectorRotationData,
} from '@/api/sectorRotation'
import { fmtFullTime } from '@/components/data-center/taskFormat'
import SectorRotationChangesPanel from '@/components/market/SectorRotationChangesPanel.vue'
import { factorStockLink, loadIndustryClose } from '@/api/closeFactors'
import { useCloseFactors } from '@/composables/useCloseFactors'

const route = useRoute()
const router = useRouter()
const result = ref<SectorRotationData>()
const loading = ref(false)
const error = ref('')
const detail = ref<SectorRotationData>()
const detailLoading = ref(false)
const detailError = ref('')
const matrix = ref<SectorRotationColumn[]>([])
const matrixLoading = ref(false)
const matrixError = ref('')
const revisionNotice = ref('')
const detailPanel = ref<HTMLDetailsElement>()
let request = 0
let detailRequest = 0
let revealDetail = false

function queryValue(key: string): string | undefined {
  const value = route.query[key]
  return typeof value === 'string' && value ? value : undefined
}

const date = computed(() => queryValue('date'))
const board = computed(() => queryValue('board_id'))
const group = computed<RotationGroup>(() => queryValue('group') === 'concept' ? 'concept' : 'industry')
const groupLabel = computed(() => group.value === 'concept' ? '概念' : '行业')
const version = computed(() => queryValue('version'))
const comparisonVersion = computed(() => queryValue('comparison_version'))
const anchorDate = computed(() => queryValue('anchor_date') ?? date.value)
const anchorVersion = computed(() => queryValue('anchor_date') ? queryValue('anchor_version') : version.value)
const anchorComparisonVersion = computed(() => queryValue('anchor_date') ? queryValue('anchor_comparison_version') : comparisonVersion.value)
const measure = computed(() => {
  const value = queryValue('measure')
  return value === 'excess' || value === 'fund_flow' ? value : 'return'
})
const fundFlow = computed(() => measure.value === 'fund_flow')
const rankingDirection = computed<RotationDirection>(() => queryValue('direction') === 'down' ? 'down' : 'up')
const window = computed(() => rotationWindows.find(value => String(value) === queryValue('window')) ?? 5)
const intraday = computed(() => queryValue('mode') === 'intraday')
const slot = computed(() => queryValue('slot'))
const slotLabels = { ready: '有排名', partial: '部分可用', unavailable: '未取得行情', missing: '缺采' }
const queryMetric = computed(() => fundFlow.value ? 'fund_flow' as const : undefined)
const rankingQuery = computed(() => ({
  date: anchorDate.value, version: anchorVersion.value, window: window.value, group: group.value, metric: queryMetric.value,
  direction: fundFlow.value ? rankingDirection.value : undefined, comparison_version: anchorComparisonVersion.value,
}))
const detailQuery = computed(() => ({ date: date.value, version: version.value, comparison_version: comparisonVersion.value,
  window: window.value, group: group.value, board_id: board.value, metric: queryMetric.value }))
const fundFlowDirection = computed(() => rankingDirection.value === 'down' ? '净流出' : '净流入')
const actualDate = computed(() => anchorDate.value ?? result.value?.trade_date ?? undefined)
const rows = computed(() => result.value?.rows ?? [])
const detailRow = computed(() => detail.value?.rows?.[0])
const detailMomentum = computed(() => detailRow.value?.momentum)
const fundFlowDays = computed(() => detailRow.value?.fund_flow_days ?? [])
const knownFundFlowDays = computed(() => fundFlowDays.value.filter(day => day.net_inflow_cny != null).length)
function priceBoard(row: { board_id: string; comparison_board_id?: string | null }) {
  return fundFlow.value ? row.comparison_board_id : row.board_id
}
function readConfirmation(source?: SectorRotationData, selected?: string, pinned?: string) {
  const version = fundFlow.value ? source?.comparison_version : source?.version
  if (intraday.value || group.value !== 'industry' || source?.group !== 'industry' || !source.trade_date || !version ||
      source.status === 'unavailable' || source.window !== window.value) return
  return loadIndustryClose(source.trade_date, String(version), window.value, selected, pinned)
}
const overviewFactors = useCloseFactors(() => readConfirmation(result.value, undefined,
  result.value?.trade_date === date.value ? queryValue('factor_version') : undefined))
const selectedPriceBoard = computed(() => detailRow.value && priceBoard(detailRow.value))
const detailFactors = useCloseFactors(() => board.value && selectedPriceBoard.value
  ? readConfirmation(detail.value, selectedPriceBoard.value, queryValue('factor_version')) : undefined)
const overviewConfirmation = computed(() => overviewFactors.data.value?.status === 'ready' ? overviewFactors.data.value : undefined)
const detailConfirmation = computed(() => detailFactors.data.value?.status === 'ready' ? detailFactors.data.value : undefined)
const selectedConfirmation = computed(() => detailConfirmation.value?.boards[selectedPriceBoard.value ?? ''])
const displayRows = computed(() => (board.value ? detail.value?.rows ?? [] : rows.value).map(row => ({
  ...row, confirmation: board.value ? selectedConfirmation.value : overviewConfirmation.value?.boards[priceBoard(row) ?? ''],
})))
watch(detailConfirmation, evidence => {
  if (evidence && board.value && date.value === evidence.trade_date && !queryValue('factor_version')) {
    void router.replace({ query: { ...route.query, factor_version: evidence.input_version }, hash: route.hash })
  }
})
const detailsTableName = computed(() => {
  if (fundFlow.value) return board.value ? '板块资金详情' : '资金净额明细'
  return board.value ? '板块详情指标' : `${groupLabel.value}轮动榜单`
})
const coverage = computed(() => result.value?.coverage)
const fundCoverage = computed(() => fundFlow.value ? coverage.value : result.value?.comparison_coverage)
const boardEvidence = computed(() => detailRow.value?.evidence)
const windowEvidence = computed(() => boardEvidence.value?.windows?.[window.value])
const conceptCloses = computed(() => Object.entries(windowEvidence.value?.index_closes ?? {}).sort(([a], [b]) => a.localeCompare(b)))
const memberEvidence = computed(() => {
  const metricKey = group.value === 'concept' ? 'change_pct' : 'contribution_pp'
  return (windowEvidence.value?.members ?? []).slice().sort((a, b) =>
    (b[metricKey] ?? -Infinity) - (a[metricKey] ?? -Infinity) || a.code.localeCompare(b.code),
  )
})
const rankingLeaders = computed(() => {
  if (!fundFlow.value && rankingDirection.value === 'up') return rows.value.filter(row => row.rank != null).slice(0, 3)
  const current = matrix.value[0]
  if (!current || current.date !== actualDate.value) return []
  const boards = new Map(rows.value.map(row => [row.board_id, row]))
  const eligible = fundFlow.value ? current.rows.filter(row => row.net_inflow_cny != null && row.net_inflow_cny !== 0)
    : current.rows.filter(row => row.return_pct != null && row.return_pct < 0)
  return eligible.slice(0, 3)
    .map(row => ({ ...boards.get(row.board_id), ...row }))
})
const leaders = computed(() => rankingLeaders.value.map(row => ({
  ...row, confirmation: overviewConfirmation.value?.boards[priceBoard(row) ?? ''],
})))
const rankedColumns = computed(() => matrix.value.map(column => {
  const byRank = new Map<number, SectorRotationColumn['rows']>()
  for (const row of column.rows) {
    const peers = byRank.get(row.rank) ?? []
    peers.push(row)
    byRank.set(row.rank, peers)
  }
  return { ...column, byRank }
}))
const ranks = computed(() => [...new Set(matrix.value.flatMap(column => column.rows.map(row => row.rank)))].sort((a, b) => a - b))

const numberFormat = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const reasons: Record<string, string> = {
  insufficient_sample: '有效成分不足', low_coverage: '有效成分覆盖不足', market_coverage: '日线覆盖未达标',
  missing_market_candidate: '该股在区间内无有效交易行情', missing_dates: '收盘点不完整',
  price_unverified: '同批前复权凭据待核验', sample_changed: '有效成分集合有变化',
  ranking_pool_changed: '参评范围有变化', comparison_unavailable: '数据不足，无法比较', amount_coverage: '成交额覆盖不足',
  concept_members_unverified: '缺少该交易日已核验的概念成分',
  concept_window_members_unverified: '所选窗口没有可核验的历史成分',
}

function reasonLabel(reason?: string | null): string | undefined {
  return reason ? reasons[reason] ?? reason : undefined
}
function metric(value: number | null | undefined, unit: string, signed = false): string {
  if (value == null) return '—'
  return `${signed && value > 0 ? '+' : ''}${numberFormat.format(value)}${unit}`
}

function updateQuery(patch: LocationQueryRaw): void {
  void router.push({ path: '/sector-rotation', query: { ...route.query, ...patch } })
}

function changeMode(event: Event): void {
  revisionNotice.value = ''
  void router.push({ path: '/sector-rotation', query: { group: group.value, date: date.value,
    mode: (event.target as HTMLSelectElement).value === 'intraday' ? 'intraday' : undefined } })
}

function changeDate(event: Event): void {
  chooseDate((event.target as HTMLInputElement).value || undefined)
}

function chooseDate(next?: string): void {
  revisionNotice.value = ''
  updateQuery({ date: next, version: undefined, comparison_version: undefined, board_id: undefined, factor_version: undefined,
    anchor_date: undefined, anchor_version: undefined, anchor_comparison_version: undefined })
}

function changeGroup(event: Event): void {
  revisionNotice.value = ''
  updateQuery({ group: (event.target as HTMLSelectElement).value, date: anchorDate.value,
    version: undefined, comparison_version: undefined, board_id: undefined, factor_version: undefined,
    anchor_date: undefined, anchor_version: undefined, anchor_comparison_version: undefined })
}

function useLatestRevision(patch: LocationQueryRaw = {}): void {
  revisionNotice.value = '旧归档没有这个窗口，正在按所选日期读取最新归档。'
  updateQuery({ version: undefined, anchor_version: undefined, factor_version: undefined, ...patch })
}

function changeWindow(event: Event): void {
  const next = (event.target as HTMLSelectElement).value
  const patch: LocationQueryRaw = { window: next }
  revisionNotice.value = ''
  if (next === '3' || next === '10') {
    for (const key of ['version', 'anchor_version', 'comparison_version', 'anchor_comparison_version']) {
      if (queryValue(key)?.startsWith('117.1-r')) {
        patch[key] = undefined
        patch.factor_version = undefined
        revisionNotice.value = '旧归档没有这个窗口，正在按所选日期读取最新归档。'
      }
    }
  }
  updateQuery(patch)
}

function changeMeasure(event: Event): void {
  const next = (event.target as HTMLSelectElement).value
  if (fundFlow.value === (next === 'fund_flow')) {
    updateQuery({ measure: next })
    return
  }
  revisionNotice.value = ''
  const hasAnchor = !!queryValue('anchor_date')
  const anchor = result.value
  const selected = board.value ? detail.value : anchor
  const mappedBoard = board.value ? detailRow.value?.comparison_board_id : undefined
  updateQuery({ measure: next, date: date.value ?? actualDate.value, board_id: mappedBoard ?? undefined,
    version: revisionText(selected?.comparison_version), comparison_version: revisionText(selected?.version),
    anchor_version: hasAnchor ? revisionText(anchor?.comparison_version) : undefined,
    anchor_comparison_version: hasAnchor ? revisionText(anchor?.version) : undefined,
  })
}

function revisionText(value: string | number | null | undefined): string | undefined {
  return value == null ? undefined : String(value)
}

function pinnedLink(boardId?: string, column?: SectorRotationColumn) {
  const revision = anchorVersion.value ?? result.value?.version
  const companion = anchorComparisonVersion.value ?? result.value?.comparison_version
  const selectedDate = column?.date ?? actualDate.value
  const selectedVersion = column ? column.version : revision
  const selectedCompanion = column ? column.comparison_version : companion
  const isEarlierColumn = !!boardId && selectedDate !== actualDate.value
  const factors = overviewConfirmation.value
  const pinnedFactors = factors && factors.trade_date === selectedDate &&
    factors.industry_version === String(fundFlow.value ? selectedCompanion : selectedVersion) ? factors.input_version : undefined
  return { path: '/sector-rotation', query: {
    ...route.query, group: group.value, date: selectedDate, version: revisionText(selectedVersion), board_id: boardId,
    comparison_version: revisionText(selectedCompanion),
    factor_version: pinnedFactors,
    anchor_date: isEarlierColumn ? actualDate.value : undefined,
    anchor_version: isEarlierColumn ? revisionText(revision) : undefined,
    anchor_comparison_version: isEarlierColumn ? revisionText(companion) : undefined,
  } }
}

function fundAmount(value?: number | null): string {
  if (value == null) return '缺失'
  if (value === 0) return '0 元'
  const absolute = Math.abs(value)
  if (absolute >= 1e8) return metric(value / 1e8, ' 亿元', true)
  if (absolute >= 1e4) return metric(value / 1e4, ' 万元', true)
  return metric(value, ' 元', true)
}

function direction(value: number | null | undefined): string | undefined {
  return value == null || value === 0 ? undefined : value > 0 ? 'up' : 'down'
}

function showDetail(event: MouseEvent, boardId: string, day?: string): void {
  if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  if (board.value === boardId && date.value === day && detailPanel.value) {
    focusDetail()
  } else {
    revealDetail = true
  }
}

function focusDetail(): void {
  if (!detailPanel.value) return
  detailPanel.value.open = true
  detailPanel.value.scrollIntoView?.({ block: 'nearest' })
  detailPanel.value.querySelector('summary')?.focus({ preventScroll: true })
}

function rankText(point?: SectorRankPoint): string {
  if (point?.rank == null) return '—'
  return `第 ${point.rank} 名${!point.comparable && point.reason_code ? ' · 不可比' : ''}`
}

function streakText(momentum: SectorMomentum): string {
  if (!momentum.consecutive_days) return momentum.streak_is_lower_bound || !momentum.observed_sessions
    ? '连续上榜待核验' : `当日未进前 ${momentum.rank_threshold}`
  return `${momentum.streak_is_lower_bound ? '至少连续' : '连续'} ${momentum.consecutive_days} 日进前 ${momentum.rank_threshold}`
}

function appearancesText(momentum: SectorMomentum): string {
  return momentum.observed_sessions ? `上榜 ${momentum.appearances} 次` : '上榜次数待核验'
}

function rankChangeText(change: number | null): string {
  if (change == null) return '待核验'
  if (change === 0) return '持平'
  return `${change > 0 ? '上升' : '下降'} ${Math.abs(change)} 位`
}

function momentumPointText(point: SectorMomentumPoint, threshold: number): string {
  if (point.status === 'outside') return `${point.rank == null ? '' : `第 ${point.rank} 名 · `}未进前 ${threshold}`
  return point.status === 'ranked' && point.rank != null ? `第 ${point.rank} 名` : '待核验'
}

async function readResult(query: Parameters<typeof getSectorRotation>[0]): Promise<SectorRotationData> {
  const response = await getSectorRotation(query)
  if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得板块轮动数据')
  if (query.metric === 'fund_flow' && response.data.metric !== 'fund_flow') throw new Error('资金排行接口尚未就绪')
  if (query.date && query.date !== response.data.trade_date) {
    throw new Error(`接口返回日期与请求的 ${query.date} 不一致。`)
  }
  if (query.version && String(response.data.version) !== query.version) {
    throw new Error(`接口返回归档与请求的 ${query.version} 不一致。`)
  }
  if (query.group && response.data.group !== query.group) throw new Error('接口返回的板块类别与请求不一致。')
  if (query.mode && (response.data.mode !== query.mode || (query.slot && query.slot !== response.data.slot))) {
    throw new Error('接口返回的盘中观察点与请求不一致。')
  }
  return response.data
}

async function load(cachedResult?: SectorRotationData): Promise<void> {
  const current = ++request
  result.value = cachedResult
  matrix.value = []
  error.value = ''
  matrixError.value = ''
  matrixLoading.value = false
  loading.value = !cachedResult
  const query = rankingQuery.value
  const direction = rankingDirection.value
  try {
    if (intraday.value) {
      const data = await readResult({ mode: 'intraday', date: date.value, group: group.value, slot: slot.value, board_id: board.value })
      if (current === request) result.value = data
      return
    }
    const data = cachedResult ?? await readResult(query)
    if (current !== request) return
    result.value = data
    if (!data.trade_date) return
    loading.value = false
    matrixLoading.value = true
    const response = await getSectorRotationMatrix({
      ...query, date: data.trade_date, version: revisionText(data.version), direction,
      comparison_version: query.comparison_version ?? revisionText(data.comparison_version),
    })
    if (current !== request) return
    if (response.code !== 200 || !response.data) throw new Error(response.msg || '未取得逐日排行')
    if (query.metric === 'fund_flow' && response.data.metric !== 'fund_flow') throw new Error('资金排行接口尚未就绪')
    if (direction === 'down' && response.data.direction !== 'down') throw new Error('跌幅榜接口尚未就绪')
    if (response.data.columns.some(column => column.rows.length && column.version == null)) {
      throw new Error('逐日排行缺少对应日期的归档版本。')
    }
    matrix.value = response.data.columns
  } catch (cause: unknown) {
    if (current === request) {
      if (result.value) matrixError.value = sectorRotationError(cause, '逐日排行读取失败')
      else error.value = sectorRotationError(cause, '板块轮动读取失败')
    }
  } finally {
    if (current === request) {
      loading.value = false
      matrixLoading.value = false
    }
  }
}

async function loadDetail(): Promise<void> {
  const current = ++detailRequest
  const shouldReveal = revealDetail
  revealDetail = false
  detail.value = undefined
  detailError.value = ''
  detailLoading.value = !!board.value && !intraday.value
  if (!detailLoading.value) return
  try {
    const data = await readResult(detailQuery.value)
    if (current !== detailRequest) return
    detail.value = data
    if (shouldReveal) {
      await nextTick()
      if (current === detailRequest) focusDetail()
    }
  } catch (cause: unknown) {
    if (current === detailRequest) detailError.value = sectorRotationError(cause, '板块详情读取失败')
  } finally {
    if (current === detailRequest) detailLoading.value = false
  }
}

function refresh(): void {
  void load()
  void loadDetail()
}

watch([rankingQuery, intraday, rankingDirection, () => intraday.value ? [slot.value, board.value] : null], ([query, view], [previousQuery, previousView]) => {
  void load(!view && query === previousQuery && view === previousView ? result.value : undefined)
}, { immediate: true })
watch([detailQuery, intraday, rankingDirection], ([query, view], [previousQuery, previousView]) => {
  if (query !== previousQuery || view !== previousView || detailLoading.value) void loadDetail()
}, { immediate: true })
onBeforeUnmount(() => { ++request; ++detailRequest })
</script>

<template>
  <section class="rotation-page" :aria-label="`${groupLabel}板块轮动`">
    <header class="rotation-toolbar">
      <div>
        <h2>{{ group === 'concept' ? '重点概念' : '行业' }}{{ intraday ? '盘中跟踪' : '日终轮动' }}</h2>
      </div>
      <div class="rotation-commands">
        <RouterLink :to="{ path: '/data-center', query: { dataset: 'sector_rotation', date: board ? date ?? actualDate : actualDate, group, metric: intraday ? 'intraday' : queryMetric } }">数据覆盖与补全</RouterLink>
        <button type="button" :disabled="loading || matrixLoading || detailLoading" @click="refresh">刷新</button>
      </div>
    </header>

    <div class="rotation-filters" aria-label="轮动查询条件">
      <div><label for="rotation-mode">观察方式</label>
        <select id="rotation-mode" :value="intraday ? 'intraday' : 'daily'" @change="changeMode">
          <option value="daily">日终轮动</option><option value="intraday">盘中跟踪</option>
        </select>
      </div>
      <div><label for="rotation-group">板块类型</label>
        <select id="rotation-group" :value="group" @change="changeGroup">
          <option value="industry">行业</option>
          <option value="concept">重点概念</option>
        </select>
      </div>
      <div><label for="rotation-date">交易日</label> <input id="rotation-date" type="date" :value="actualDate ?? ''" @change="changeDate"></div>
      <div v-if="intraday"><label for="rotation-slot">观察时点（北京时间）</label>
        <select id="rotation-slot" :value="slot ?? ''" @change="updateQuery({ slot: ($event.target as HTMLSelectElement).value || undefined })">
          <option value="">最近应采时点</option>
          <option v-if="slot && !result?.slots?.some(item => item.slot === slot)" :value="slot">{{ slot }}</option>
          <option v-for="item in result?.slots" :key="item.slot" :value="item.slot">{{ item.slot }} · {{ slotLabels[item.status] }}</option>
        </select>
      </div>
      <div v-if="!intraday"><label for="rotation-window">交易日窗口</label>
        <select id="rotation-window" :value="window" @change="changeWindow">
          <option v-for="item in rotationWindows" :key="item" :value="item">近 {{ item }} 个交易日</option>
        </select>
      </div>
      <div v-if="!intraday"><label for="rotation-direction">排行方向</label>
        <select id="rotation-direction" :value="rankingDirection" @change="updateQuery({ direction: ($event.target as HTMLSelectElement).value })">
          <option value="up">{{ fundFlow ? '净流入靠前' : '涨幅靠前' }}</option>
          <option value="down">{{ fundFlow ? '净流出靠前' : '跌幅靠前' }}</option>
        </select>
      </div>
      <div v-if="!intraday"><label for="rotation-measure">排名依据</label>
        <select id="rotation-measure" :value="measure" @change="changeMeasure">
          <option value="return">区间涨跌幅</option>
          <option value="excess">相对沪深 300</option>
          <option value="fund_flow">主力净买额</option>
        </select>
      </div>
      <button v-if="anchorDate" type="button" @click="chooseDate()">{{ intraday ? '回到今日' : '最近已发布' }}</button>
      <RouterLink v-if="board" :to="intraday ? { path: '/sector-rotation', query: { ...route.query, board_id: undefined } } : pinnedLink()">返回{{ groupLabel }}榜单</RouterLink>
    </div>

    <p v-if="revisionNotice" class="rotation-notice" role="status">{{ revisionNotice }}</p>
    <p v-if="loading" role="status" class="rotation-notice">正在读取{{ intraday ? '盘中观察' : '日终轮动' }}…</p>
    <p v-else-if="error" role="alert" class="rotation-notice error">{{ error }}</p>
    <template v-else-if="intraday && result">
      <p role="status" class="rotation-notice">
        {{ result.trade_date }} {{ result.slot }} · {{ result.reason || '已归档' }}
        <span v-if="result.coverage?.board_count != null"> · 参评 {{ result.coverage.ranked_count }} / {{ result.coverage.board_count }} 个板块</span>
        <span v-if="result.coverage?.market_count != null"> · 有效 A 股 {{ result.coverage.market_valid }} / {{ result.coverage.market_count }}</span>
        <span v-if="result.coverage?.source"> · {{ result.coverage.source }}</span>
        <RouterLink v-if="result.previous_valid_slot" :to="{ query: { ...route.query, date: result.trade_date, slot: result.previous_valid_slot } }">
          查看前一有效观察 {{ result.previous_valid_slot }}
        </RouterLink>
      </p>
      <div v-if="rows.length" class="rotation-table">
        <table aria-label="盘中板块观察"><thead><tr><th>板块</th><th>名次</th><th>较上一时点</th><th>较昨收</th><th>相对沪深 300</th>
          <th>上涨广度</th><th>累计成交额</th><th v-if="group === 'industry'">市场份额</th><th>行情时点</th></tr></thead>
          <tbody><tr v-for="row in rows" :key="row.board_id"><th><RouterLink :to="row.evidence_link!">{{ row.name }}</RouterLink></th>
            <td>{{ row.rank ?? '待核验' }}</td><td>{{ rankChangeText(row.rank_change ?? null) }}</td><td>{{ metric(row.return_pct, '%', true) }}</td>
            <td>{{ metric(row.excess_pp, ' 个百分点', true) }}</td><td>{{ metric(row.breadth_pct, '%') }}</td>
            <td>{{ row.amount == null ? '—' : metric(row.amount / 1e8, ' 亿元') }}</td>
            <td v-if="group === 'industry'">{{ metric(row.amount_share_pct, '%') }}</td><td>{{ row.as_of?.slice(11, 19) ?? '—' }}</td>
          </tr></tbody></table>
      </div>
      <div v-if="board && result.trajectory?.length" class="rotation-table">
        <table aria-label="板块盘中轨迹"><thead><tr><th>观察时点</th><th>较昨收</th><th>相对沪深 300</th><th>名次</th></tr></thead>
          <tbody><tr v-for="point in result.trajectory" :key="point.slot"><th><RouterLink :to="{ query: { ...route.query, date: result.trade_date, slot: point.slot } }">
            {{ point.slot }}</RouterLink></th><td>{{ metric(point.return_pct, '%', true) }}</td><td>{{ metric(point.excess_pp, ' 个百分点', true) }}</td><td>{{ point.rank ?? '待核验' }}</td></tr></tbody>
        </table>
      </div>
    </template>
    <template v-else-if="result">
      <p v-if="fundCoverage" class="momentum-scope">
        <span v-if="fundCoverage.source">{{ fundCoverage.source }}</span>
        <span v-if="fundCoverage.scope">{{ fundCoverage.source ? ' · ' : '' }}{{ fundCoverage.scope }}</span>
        <span v-if="fundCoverage.observed_board_count != null && fundCoverage.board_count != null">
          {{ fundCoverage.source || fundCoverage.scope ? ' · ' : '' }}资金覆盖 {{ fundCoverage.observed_board_count }} / {{ fundCoverage.board_count }} 个板块
        </span>
      </p>
      <section v-if="leaders.length" aria-labelledby="rotation-leaders-heading" class="rotation-section">
        <div class="rotation-section-heading">
          <h3 id="rotation-leaders-heading">{{ fundFlow ? `${fundFlowDirection}靠前` : rankingDirection === 'down' ? '跌幅靠前' : '领先' }}{{ groupLabel }}</h3>
          <span v-if="actualDate"><time :datetime="actualDate">{{ actualDate }}</time> · 近 {{ window }} 日</span>
        </div>
        <div class="rotation-leaders">
          <RouterLink v-for="row in leaders" :key="row.board_id" :to="pinnedLink(row.board_id, fundFlow || rankingDirection === 'down' ? matrix[0] : undefined)" class="rotation-leader"
                      :class="{ selected: board === row.board_id && date === actualDate }" @click="showDetail($event, row.board_id, actualDate)">
            <span class="leader-label"><span class="leader-rank">{{ fundFlow ? fundFlowDirection : rankingDirection === 'down' ? '跌幅' : '' }}第 {{ row.rank }} 名</span><strong>{{ row.name }}</strong></span>
            <span class="rotation-values">
              <span class="leader-value rotation-return-value" :class="direction(row.return_pct)">
                <span class="visually-hidden">区间涨跌幅 </span>{{ metric(row.return_pct, '%', true) }}
              </span>
              <span class="rotation-fund-value">主力净买额 <strong :class="direction(row.net_inflow_cny)">{{ fundAmount(row.net_inflow_cny) }}</strong></span>
              <small v-if="measure === 'excess'" class="rotation-extra-value">相对沪深 300 {{ metric(row.excess_pp, ' 个百分点', true) }}</small>
            </span>
            <span v-if="!fundFlow" class="leader-evidence">
              <span v-if="row.breadth_pct != null">上涨占比 {{ metric(row.breadth_pct, '%') }}</span>
              <span>{{ row.state_label || '待核验' }}</span>
            </span>
            <span v-if="!fundFlow && rankingDirection === 'up' && row.momentum" class="leader-momentum">
              {{ streakText(row.momentum) }} · 近 {{ row.momentum.lookback_sessions }} 个交易日{{ appearancesText(row.momentum) }}
            </span>
            <span v-if="row.confirmation" class="leader-confirmation">
              <span>收益中位数 {{ metric(row.confirmation.median_return_pct, '%', true) }} <small>（{{ row.confirmation.return_count }}/{{ row.confirmation.mapped_count }}）</small></span>
              <span>63 日正动量 {{ metric(row.confirmation.positive_pct, '%') }} <small>（{{ row.confirmation.momentum_count }}/{{ row.confirmation.mapped_count }} 有效）</small></span>
            </span>
          </RouterLink>
        </div>
      </section>

      <p v-if="group === 'industry' && (overviewFactors.error.value || overviewFactors.data.value?.status === 'missing')" class="momentum-scope" role="status">
        行业成分确认 · {{ overviewFactors.error.value || (overviewFactors.data.value?.status === 'missing' ? overviewFactors.data.value.reason : '') }}
      </p>
      <SectorRotationChangesPanel v-if="actualDate" :date="actualDate" :group="group" :window="window"
        :version="revisionText(fundFlow ? result.comparison_version : result.version)"
        :fund-version="revisionText(fundFlow ? result.version : result.comparison_version)" />

      <section v-if="matrixLoading || matrixError || matrix.length" aria-labelledby="rotation-matrix-heading" class="rotation-section">
        <div class="rotation-section-heading">
          <h3 id="rotation-matrix-heading">{{ fundFlow ? `交易日${fundFlowDirection}排行` : rankingDirection === 'down' ? '交易日跌幅排行' : '交易日排行' }}</h3>
          <span>最近 5 个交易日 · 第 1 至 10 名<template v-if="!fundFlow && rankingDirection === 'down'"> · 按区间实际跌幅排列</template></span>
        </div>
        <p v-if="matrixLoading" role="status" class="rotation-notice">正在读取逐日排行…</p>
        <p v-else-if="matrixError" role="alert" class="rotation-notice error">{{ matrixError }}</p>
        <div v-else class="rotation-table rotation-matrix" role="region" aria-label="近 5 个交易日排名" tabindex="0">
          <table aria-label="交易日排行矩阵">
            <thead><tr>
              <th scope="col">排名</th>
              <th v-for="column in rankedColumns" :key="column.date" scope="col">
                <time :datetime="column.date" :title="column.date">{{ column.date.slice(5) }}</time>
              </th>
            </tr></thead>
            <tbody>
              <tr v-for="rank in ranks.length ? ranks : [1]" :key="rank">
                <th scope="row" :class="{ 'leading-rank': rank <= 3 }">{{ ranks.length ? rank : '—' }}</th>
                <td v-for="column in rankedColumns" :key="column.date">
                  <RouterLink v-for="row in column.byRank.get(rank)" :key="row.board_id" :to="pinnedLink(row.board_id, column)"
                              class="rotation-cell" :class="{ selected: board === row.board_id && date === column.date }"
                              @click="showDetail($event, row.board_id, column.date)">
                    <span>{{ row.name }}</span>
                    <strong class="rotation-return-value" :class="direction(row.return_pct)">
                      <span class="visually-hidden">区间涨跌幅 </span>{{ metric(row.return_pct, '%', true) }}
                    </strong>
                    <small class="rotation-fund-value">主力净买额 <strong :class="direction(row.net_inflow_cny)">{{ fundAmount(row.net_inflow_cny) }}</strong></small>
                    <small v-if="measure === 'excess'" class="rotation-extra-value">相对基准 {{ metric(row.excess_pp, ' 个百分点', true) }}</small>
                    <small v-if="(fundFlow || rankingDirection === 'down') && row.fall_streak != null && row.fall_streak > 0" class="rotation-cell-streak">
                      {{ row.fall_streak_is_lower_bound ? '至少' : '' }}连跌 {{ row.fall_streak }} 日
                    </small>
                    <small v-else-if="row.rise_streak != null && row.rise_streak > 0" class="rotation-cell-streak">
                      {{ row.rise_streak_is_lower_bound ? '至少' : '' }}连涨 {{ row.rise_streak }} 日
                    </small>
                  </RouterLink>
                  <small v-if="!column.rows.length && rank === (ranks[0] ?? 1)" class="matrix-empty" :title="column.reason || undefined">
                    {{ (fundFlow || rankingDirection === 'down') && column.reason ? column.reason : column.version ? `暂无可排名${groupLabel}` : '未归档' }}
                  </small>
                  <span v-else-if="!column.byRank.has(rank)" class="matrix-empty" :aria-label="column.rows.length ? '该名次空缺' : '暂无数据'">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <p v-if="detailLoading" role="status" class="rotation-notice">正在读取板块详情…</p>
      <p v-else-if="detailError" role="alert" class="rotation-notice error">{{ detailError }}</p>
      <p v-else-if="board && detail?.status === 'unavailable'" role="status" class="rotation-notice">
        {{ detail.reason }}
        <button v-if="detail.reason_code === 'window_not_archived' && version && result.reason_code !== 'window_not_archived'"
                type="button" @click="useLatestRevision({ anchor_version: queryValue('anchor_version') })">读取所选日期最新归档</button>
      </p>

      <details v-if="displayRows.length" ref="detailPanel" class="rotation-expanded" :open="board ? true : undefined">
        <summary>{{ board ? `${detailRow?.name} · ${fundFlow ? '资金详情' : '板块详情'}` : fundFlow ? '查看当日资金明细' : `查看当日${rankingDirection === 'down' ? '正式' : '完整'}${groupLabel}榜单` }}
          <span v-if="board && detail?.trade_date" class="detail-summary-date">{{ detail.trade_date }} · {{ detail.version }}</span>
        </summary>
        <h3 v-if="board" class="visually-hidden">{{ detailRow?.name }} · {{ fundFlow ? '资金详情' : '板块详情' }}</h3>
        <section v-if="board && group === 'industry'" class="rotation-momentum" aria-labelledby="industry-confirm-title">
          <h4 id="industry-confirm-title">行业成分确认</h4>
          <p v-if="detailFactors.loading.value" role="status">正在读取逐股证据…</p>
          <p v-else-if="detailFactors.error.value" role="alert">{{ detailFactors.error.value }}</p>
          <template v-else-if="selectedConfirmation && detailConfirmation">
            <p>近 {{ window }} 日成分收益中位数 <strong>{{ metric(selectedConfirmation.median_return_pct, '%', true) }}</strong>
              · 63 日正动量 <strong>{{ metric(selectedConfirmation.positive_pct, '%') }}</strong>
              （{{ selectedConfirmation.positive_count }} / {{ selectedConfirmation.momentum_count }} 只有效成分）</p>
            <p class="momentum-scope">共 {{ selectedConfirmation.mapped_count }} 只成分 · 收益有效 {{ selectedConfirmation.return_count }} 只
              · 动量有效 {{ selectedConfirmation.momentum_count }} 只 · 两项均有效 {{ selectedConfirmation.joint_count }} 只</p>
            <details class="momentum-history">
              <summary>查看 {{ selectedConfirmation.mapped_count }} 只成分的逐股确认证据</summary>
              <p class="momentum-scope">收益窗口 {{ selectedConfirmation.dates[0] }} 至 {{ selectedConfirmation.dates[selectedConfirmation.dates.length - 1] }}
                · 行业 {{ detailConfirmation.industry_version }} · 收盘因子 <code class="factor-version">{{ detailConfirmation.input_version }}</code></p>
              <div class="rotation-table" role="region" aria-label="行业确认逐股证据" tabindex="0">
                <table aria-label="行业确认逐股证据"><thead><tr><th scope="col">成分股</th><th scope="col">近 {{ window }} 日收益</th>
                  <th scope="col">63 日动量</th><th scope="col">证据缺口</th></tr></thead>
                  <tbody><tr v-for="member in selectedConfirmation.members" :key="member.code">
                    <th scope="row"><RouterLink :to="factorStockLink(member.code, 'momentum_63d', detailConfirmation.trade_date, detailConfirmation.input_version)">
                      {{ member.name || member.code }}</RouterLink> <small v-if="member.name">{{ member.code }}</small></th>
                    <td>{{ metric(member.return_pct, '%', true) }}</td><td>{{ metric(member.momentum_63d == null ? null : member.momentum_63d * 100, '%', true) }}</td>
                    <td>{{ [member.return_reason, member.momentum_reason].filter(Boolean).join('；') || '—' }}</td>
                  </tr></tbody></table>
              </div>
            </details>
          </template>
          <p v-else role="status" class="momentum-scope">{{ detailFactors.data.value?.status === 'missing' ? detailFactors.data.value.reason : '缺少对应的日终行业归档' }}</p>
        </section>
        <section v-if="!fundFlow && detailMomentum" class="rotation-momentum" aria-labelledby="sector-momentum-heading">
          <h4 id="sector-momentum-heading">轮动动能</h4>
          <dl class="momentum-metrics">
            <div>
              <dt>连续上榜</dt>
              <dd>
                {{ streakText(detailMomentum) }}
                <small v-if="detailMomentum.since && !detailMomentum.streak_is_lower_bound">
                  自 <time :datetime="detailMomentum.since">{{ detailMomentum.since }}</time>
                </small>
              </dd>
            </div>
            <div><dt>近 {{ detailMomentum.lookback_sessions }} 个交易日</dt><dd>{{ appearancesText(detailMomentum) }}</dd></div>
            <div><dt>名次变化</dt><dd>{{ rankChangeText(detailMomentum.rank_change) }}</dd></div>
          </dl>
          <p class="momentum-scope">
            按近 {{ window }} 日超额排名的前 {{ detailMomentum.rank_threshold }} 名统计，已核验 {{ detailMomentum.observed_sessions }} / {{ detailMomentum.lookback_sessions }} 个交易日。
            <template v-if="detailMomentum.observed_sessions < detailMomentum.lookback_sessions">其余日期待核验。</template>
          </p>
          <details v-if="detailRow?.momentum_history?.length" class="momentum-history">
            <summary>查看逐日上榜轨迹</summary>
            <ol class="momentum-track">
              <li v-for="point in detailRow.momentum_history" :key="point.trade_date">
                <time :datetime="point.trade_date">{{ point.trade_date }}</time>
                <span>{{ momentumPointText(point, detailMomentum.rank_threshold) }}</span>
              </li>
            </ol>
          </details>
        </section>
        <div class="rotation-table" role="region" :aria-label="detailsTableName" tabindex="0">
          <table :aria-label="detailsTableName">
            <thead v-if="fundFlow">
              <tr><th scope="col">{{ groupLabel }}</th>
                <template v-if="group === 'industry'"><th scope="col">成分收益中位数</th><th scope="col">63 日正动量占比</th><th scope="col">有效数（收益 / 动量 / 总数）</th></template>
                <th v-if="!board" scope="col">排名</th><th scope="col">区间涨跌幅</th><th scope="col">主力净买额</th><th scope="col">缺项</th></tr>
            </thead>
            <thead v-else>
              <tr>
                <th scope="col">{{ groupLabel }}</th>
                <template v-if="group === 'industry'"><th scope="col">成分收益中位数</th><th scope="col">63 日正动量占比</th><th scope="col">有效数（收益 / 动量 / 总数）</th></template>
                <th scope="col">正式排名</th><th scope="col">轮动状态</th>
                <th scope="col">区间涨跌幅</th><th scope="col">主力净买额</th><th scope="col">相对基准</th><th scope="col">上涨广度</th>
                <th scope="col">有效样本</th><th scope="col">{{ group === 'concept' ? '概念成交额' : '成交额' }}</th>
                <template v-if="group === 'industry'"><th scope="col">全市场占比</th><th scope="col">占比较前 5 日</th></template>
                <th v-else scope="col">较自身前 5 日均额</th><th scope="col">前三成分占比</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in displayRows" :key="row.board_id">
                <th scope="row">
                  <RouterLink v-if="!board" :to="pinnedLink(row.board_id)" :data-board-id="row.board_id"
                              @click="showDetail($event, row.board_id, actualDate)">{{ row.name }}</RouterLink>
                  <template v-else>{{ row.name }}</template>
                </th>
                <template v-if="group === 'industry'">
                  <td>{{ metric(row.confirmation?.median_return_pct, '%', true) }}</td><td>{{ metric(row.confirmation?.positive_pct, '%') }}</td>
                  <td>{{ row.confirmation ? [row.confirmation.return_count, row.confirmation.momentum_count, row.confirmation.mapped_count].join(' / ') : '待核验' }}</td>
                </template>
                <template v-if="fundFlow">
                  <td v-if="!board">{{ row.rank ?? '—' }}</td>
                  <td :class="direction(row.return_pct)">{{ metric(row.return_pct, '%', true) }}</td>
                  <td :class="direction(row.net_inflow_cny)">{{ fundAmount(row.net_inflow_cny) }}</td>
                  <td>{{ row.reason || (row.net_inflow_cny == null ? '资金数据待核验' : '—') }}</td>
                </template>
                <template v-else>
                <td>{{ row.rank ?? '—' }}</td><td>{{ row.state_label || '待核验' }}</td>
                <td :class="direction(row.return_pct)">{{ metric(row.return_pct, '%', true) }}</td>
                <td :class="direction(row.net_inflow_cny)">{{ fundAmount(row.net_inflow_cny) }}</td><td>{{ metric(row.excess_pp, ' 个百分点', true) }}</td>
                <td>{{ metric(row.breadth_pct, '%') }}</td>
                <td>{{ row.valid_count == null || row.candidate_count == null || (group === 'concept' && !row.candidate_count)
                  ? '—' : `${row.valid_count} / ${row.candidate_count}` }}</td>
                <td>{{ metric(row.amount == null ? null : row.amount / 1e8, ' 亿元') }}</td>
                <template v-if="group === 'industry'">
                  <td>{{ metric(row.amount_share_pct, '%') }}</td><td>{{ metric(row.amount_share_change_pp, ' 个百分点', true) }}</td>
                </template>
                <td v-else>{{ metric(row.amount_vs_avg5_pct, '%', true) }}</td>
                <td>{{ metric(row.concentration_pct, '%') }}</td>
                </template>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="fundFlow && detailRow" class="board-evidence">
          <p v-if="detail?.coverage?.source || detail?.coverage?.scope">
            {{ detail.coverage.source }}<template v-if="detail.coverage.source && detail.coverage.scope"> · </template>{{ detail.coverage.scope }}
          </p>
          <p v-if="fundFlowDays.length">已核验 {{ knownFundFlowDays }} / {{ window }} 个交易日</p>
          <details v-if="fundFlowDays.length">
            <summary>查看逐日资金净额</summary>
            <div class="rotation-table" role="region" aria-label="逐日资金净额" tabindex="0">
              <table aria-label="逐日资金净额">
                <thead><tr><th scope="col">交易日</th><th scope="col">主力资金净额</th></tr></thead>
                <tbody><tr v-for="day in fundFlowDays" :key="day.trade_date">
                  <th scope="row"><time :datetime="day.trade_date">{{ day.trade_date }}</time></th>
                  <td :class="direction(day.net_inflow_cny)">{{ fundAmount(day.net_inflow_cny) }}</td>
                </tr></tbody>
              </table>
            </div>
          </details>
        </div>
        <div v-else-if="detailRow" class="board-evidence">
          <p v-if="detailRow.reason">参评缺项 · {{ detailRow.reason }}</p>
          <p v-if="group === 'concept' && detailRow.valid_bar_count != null && detailRow.candidate_bar_count != null">
            概念指数收盘覆盖 {{ detailRow.valid_bar_count }} / {{ detailRow.candidate_bar_count }} 个交易日
            <template v-if="boardEvidence?.board_code"> · {{ boardEvidence.board_code }}</template>
          </p>
          <p v-if="detailRow.breadth_pct == null && (detailRow.breadth_reason || detailRow.breadth_reason_code)">
            上涨广度 · {{ detailRow.breadth_reason || reasonLabel(detailRow.breadth_reason_code) }}
          </p>
          <p v-if="detailRow.amount_valid_count != null && detailRow.amount_candidate_count != null">
            成交额覆盖 {{ detailRow.amount_valid_count }} / {{ detailRow.amount_candidate_count }} 只
            <template v-if="detailRow.amount_reason_code"> · {{ reasonLabel(detailRow.amount_reason_code) }}</template>
          </p>
          <p v-if="boardEvidence?.turnover?.leaders?.length">
            成交额前三
            <span v-for="member in boardEvidence.turnover.leaders" :key="member.code" class="turnover-leader">
              <RouterLink :to="{ path: `/stock/${member.code}` }">{{ member.code }}</RouterLink>
              {{ metric(member.amount == null ? null : member.amount / 1e8, ' 亿元') }}
            </span>
          </p>
          <details v-if="detailRow.rank_history?.length">
            <summary>查看该{{ groupLabel }}的近 5 日超额排名轨迹</summary>
            <ul class="rotation-history"><li v-for="point in detailRow.rank_history" :key="point.trade_date">
              <time :datetime="point.trade_date">{{ point.trade_date }}</time> · {{ rankText(point) }}
              <small v-if="point.reason_code"> · {{ reasonLabel(point.reason_code) }}</small>
            </li></ul>
          </details>
          <details v-if="group === 'concept' && conceptCloses.length">
            <summary>查看概念指数收盘证据</summary>
            <p v-if="boardEvidence?.source">{{ boardEvidence.source }}</p>
            <p v-if="windowEvidence?.missing_dates?.length">缺少行情日期 {{ windowEvidence.missing_dates.join('、') }}</p>
            <ul class="rotation-history"><li v-for="[day, close] in conceptCloses" :key="day">
              <time :datetime="day">{{ day }}</time> · {{ close }} 点
            </li></ul>
          </details>
          <details v-if="memberEvidence.length">
            <summary>查看 {{ memberEvidence.length }} 只成分{{ group === 'concept' ? '的收盘行情' : '的收益贡献和证据' }}</summary>
            <p v-if="windowEvidence?.dates.length">核验收盘日 {{ windowEvidence.dates.join('、') }}</p>
            <div class="rotation-table" role="region" :aria-label="group === 'concept' ? '概念成分收盘行情' : '成分贡献与证据'" tabindex="0">
              <table :aria-label="group === 'concept' ? '概念成分收盘行情' : '成分贡献与证据'">
                <thead><tr>
                  <th scope="col">证券</th>
                  <template v-if="group === 'concept'">
                    <th scope="col">当日涨跌幅</th><th scope="col">成交额</th><th scope="col">行情时点（北京时间）</th>
                  </template>
                  <template v-else>
                    <th scope="col">区间收益</th><th scope="col">收益贡献</th><th scope="col">成交额</th>
                    <th scope="col">收盘价取证时间（北京时间）</th><th scope="col">缺口</th>
                  </template>
                </tr></thead>
                <tbody><tr v-for="member in memberEvidence" :key="member.code">
                  <th scope="row"><RouterLink :to="{ path: `/stock/${member.code}` }">{{ member.code }}</RouterLink></th>
                  <td>{{ metric(group === 'concept' ? member.change_pct : member.return_pct, '%', true) }}</td>
                  <td v-if="group === 'industry'">{{ metric(member.contribution_pp, ' 个百分点', true) }}</td>
                  <td>{{ metric(member.amount == null ? null : member.amount / 1e8, ' 亿元') }}</td>
                  <td>{{ fmtFullTime(group === 'concept' ? member.as_of : member.proof_read_at) }}</td>
                  <td v-if="group === 'industry'">{{ reasonLabel(member.reason_code) ?? '—' }}</td>
                </tr></tbody>
              </table>
            </div>
          </details>
        </div>
      </details>

      <div v-if="result.status === 'unavailable'" class="rotation-notice" role="status">
        {{ result.reason || result.reason_code || (fundFlow ? '该日暂无资金归档' : '该日暂无轮动结果') }}
        <button v-if="result.reason_code === 'window_not_archived' && anchorVersion" type="button" @click="useLatestRevision()">读取所选日期最新归档</button>
      </div>
      <details v-if="result.status !== 'unavailable'" class="rotation-expanded">
        <summary>{{ fundFlow ? '资金归档与覆盖' : '归档与覆盖' }} <span v-if="result.status === 'partial'" class="detail-summary-date">部分可核验</span></summary>
        <dl class="rotation-meta" aria-label="本次日终结果">
        <div v-if="actualDate"><dt>交易日</dt><dd>{{ actualDate }}</dd></div>
        <div v-if="result.as_of"><dt>{{ fundFlow ? '资金截至' : '行情截至' }}（北京时间）</dt><dd>{{ fmtFullTime(result.as_of) }}</dd></div>
        <div v-if="result.version != null"><dt>归档版本</dt><dd>{{ result.version }}</dd></div>
        <div v-if="result.published_at"><dt>发布时间（北京时间）</dt><dd>{{ fmtFullTime(result.published_at) }}</dd></div>
        <template v-if="!fundFlow">
          <div v-if="result.benchmark"><dt>基准 · {{ result.benchmark.name || '沪深 300' }}</dt><dd>{{ metric(result.benchmark.return_pct, '%', true) }}</dd></div>
          <div v-if="coverage?.ranked_count != null && coverage.board_count != null"><dt>{{ groupLabel }}参评</dt><dd>{{ coverage.ranked_count }} / {{ coverage.board_count }}</dd></div>
          <div v-if="group === 'industry' && coverage?.mapped_count != null && coverage.market_count != null"><dt>行业分类覆盖</dt><dd>{{ coverage.mapped_count }} / {{ coverage.market_count }} 只</dd></div>
          <div v-if="coverage?.source"><dt>来源</dt><dd>{{ coverage.source }}</dd></div>
          <div v-if="group === 'concept' && coverage?.member_snapshot_count != null"><dt>成分快照</dt><dd>{{ coverage.member_snapshot_count }} 个概念</dd></div>
        </template>
        </dl>
        <div v-if="result.status !== 'ready' || coverage?.missing_dates?.length || coverage?.classification_mode || coverage?.mapping_date" class="rotation-notice" role="status">
        <p v-if="result.status !== 'ready'"><strong>{{ result.status === 'partial' ? '部分可核验' : '暂不可用' }}</strong>
          <template v-if="result.reason || result.reason_code"> · {{ result.reason || result.reason_code }}</template>
        </p>
        <p v-if="!fundFlow && (coverage?.classification_mode || coverage?.mapping_date)">
          {{ group === 'concept' ? coverage.scope || '重点概念池' : coverage.classification_mode === 'current_classification' ? '按当前行业分类回算' : '归档时使用的行业分类' }}
          <template v-if="group === 'industry' && coverage.mapping_date"> · 映射日期 {{ coverage.mapping_date }}</template>
        </p>
        <p v-if="coverage?.missing_dates?.length">缺少{{ fundFlow ? '资金' : '行情' }}日期 {{ coverage.missing_dates.join('、') }}</p>
        <ul v-if="coverage?.unranked_reasons?.length" class="rotation-gaps" aria-label="未参评原因">
          <li v-for="entry in coverage.unranked_reasons" :key="entry.reason">{{ entry.count }} 个板块 · {{ entry.reason }}</li>
        </ul>
        </div>
      </details>
    </template>
  </section>
</template>

<style scoped>
.rotation-page { min-inline-size: 0; padding: var(--space-5); display: grid; grid-template-columns: minmax(0, 1fr); align-content: start; gap: var(--space-4); container-type: inline-size; }
.rotation-toolbar, .rotation-commands, .rotation-filters, .rotation-filters > div, .rotation-meta {
  display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-2) var(--space-4);
}
.rotation-toolbar { justify-content: space-between; }
.rotation-toolbar h2 { font-size: var(--text-xl); }
.rotation-page a { color: var(--color-primary-hover); }
.rotation-page a:hover { text-decoration: underline; }
.rotation-page a:focus-visible, .rotation-page summary:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 2px; }
.rotation-page input, .rotation-page select, .rotation-page button {
  min-block-size: 34px; padding: var(--space-1) var(--space-2); font: inherit; color: var(--color-text);
  background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md);
}
.rotation-page button:disabled { opacity: .55; }
.rotation-meta, .rotation-notice, .rotation-table {
  background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-lg);
}
.rotation-meta, .rotation-notice { padding: var(--space-3) var(--space-4); }
.rotation-meta { align-items: start; row-gap: var(--space-3); }
.rotation-meta dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
.rotation-meta dd { margin: 0; font-weight: 600; font-variant-numeric: tabular-nums; }
.rotation-notice p + p { margin-block-start: var(--space-1); }
.rotation-notice.error { color: var(--color-danger); }
.board-evidence { color: var(--color-text-secondary); }
.board-evidence > * + * { margin-block-start: var(--space-2); }
.board-evidence summary { cursor: pointer; color: var(--color-primary-hover); }
.board-evidence details p, .board-evidence details .rotation-table { margin-block-start: var(--space-2); }
.turnover-leader { display: inline-block; margin-inline-start: var(--space-2); }
.rotation-table { max-inline-size: 100%; max-block-size: 26rem; overflow: auto; }
.rotation-table:focus-visible { outline: 2px solid var(--color-primary); outline-offset: 1px; }
table { inline-size: 100%; border-collapse: separate; border-spacing: 0; font-variant-numeric: tabular-nums; }
thead { position: sticky; inset-block-start: 0; z-index: 2; }
th, td { white-space: nowrap; text-align: start; padding: var(--space-2) var(--space-3); border-block-end: 1px solid var(--color-border-light); }
th { font-weight: 600; background: var(--color-surface); }
thead th { background: var(--color-surface-alt); }
th:first-child { position: sticky; inset-inline-start: 0; z-index: 1; }
tr:last-child td, tbody tr:last-child th { border-block-end: none; }
.rotation-section { display: grid; gap: var(--space-2); min-inline-size: 0; }
.rotation-section-heading { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: var(--space-1) var(--space-3); }
.rotation-section-heading h3 { font-size: var(--text-lg); }
.rotation-section-heading > span, .detail-summary-date { color: var(--color-text-secondary); font-size: var(--text-sm); font-variant-numeric: tabular-nums; }
.rotation-leaders { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1px; background: var(--color-border-light); border: 1px solid var(--color-border); border-radius: var(--radius-lg); overflow: hidden; }
.rotation-page .rotation-leader, .rotation-page .rotation-cell { color: var(--color-text); text-decoration: none; }
.rotation-leader { display: grid; gap: var(--space-1); padding: var(--space-3) var(--space-4); background: var(--color-surface); min-inline-size: 0; }
.rotation-leader:focus-visible, .rotation-cell:focus-visible { outline-offset: -2px; }
.rotation-page .rotation-leader:hover, .rotation-page .rotation-cell:hover, .rotation-leader.selected, .rotation-cell.selected { background: var(--color-primary-bg); text-decoration: none; }
.leader-label, .leader-evidence { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 var(--space-2); }
.leader-label strong { overflow-wrap: anywhere; }
.leader-rank, .leader-evidence, .leader-momentum { color: var(--color-text-secondary); font-size: var(--text-sm); }
.leader-momentum { font-variant-numeric: tabular-nums; }
.leader-confirmation { display: flex; flex-wrap: wrap; gap: 0 var(--space-2); padding-block-start: var(--space-1); border-block-start: 1px solid var(--color-border-light); font-size: var(--text-sm); }
.leader-confirmation small { color: var(--color-text-secondary); }
.factor-version { overflow-wrap: anywhere; }
.rotation-values { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 var(--space-3); }
.leader-value { font-size: var(--text-xl); font-weight: 700; font-variant-numeric: tabular-nums; }
.rotation-fund-value, .rotation-extra-value { color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.leader-value, .rotation-fund-value, .rotation-extra-value { white-space: nowrap; }
.rotation-fund-value strong { font-weight: 650; }
.up { color: var(--color-up); }
.down { color: var(--color-down); }
.rotation-matrix { max-block-size: min(49vh, 29rem); }
.rotation-matrix table { min-inline-size: 49rem; table-layout: fixed; }
.rotation-matrix th:first-child { inline-size: 4.25rem; }
.rotation-matrix th, .rotation-matrix td { text-align: center; border-inline-end: 1px solid var(--color-border-light); }
.rotation-matrix th:last-child, .rotation-matrix td:last-child { border-inline-end: 0; }
.rotation-matrix thead th:nth-child(2) { color: var(--color-primary-hover); }
.rotation-matrix tbody th { background: var(--color-surface-alt); }
.rotation-matrix tbody th.leading-rank { color: var(--color-primary-hover); }
.rotation-matrix td { padding: 0; white-space: normal; vertical-align: middle; }
.rotation-cell { display: grid; align-content: center; justify-items: center; min-block-size: 3.1rem; gap: 1px; padding: var(--space-1) var(--space-2); overflow-wrap: anywhere; }
.rotation-cell-streak { color: var(--color-text-secondary); font-size: var(--text-xs); }
.rotation-cell + .rotation-cell { border-block-start: 1px dashed var(--color-border-light); }
.rotation-cell.selected { box-shadow: inset 0 0 0 1px var(--color-primary); }
.matrix-empty { display: block; color: var(--color-text-secondary); padding: var(--space-2); }
.rotation-expanded { min-inline-size: 0; padding: var(--space-3) var(--space-4); border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface); }
.rotation-expanded > summary { cursor: pointer; font-weight: 650; }
.rotation-expanded > * + * { margin-block-start: var(--space-3); }
.detail-summary-date { margin-inline-start: var(--space-2); font-weight: 400; }
.rotation-momentum { display: grid; gap: var(--space-2); }
.rotation-momentum h4 { font-size: var(--text-base); }
.momentum-metrics { display: flex; flex-wrap: wrap; gap: var(--space-2) var(--space-6); }
.momentum-metrics dt, .momentum-metrics small, .momentum-scope { color: var(--color-text-secondary); font-size: var(--text-sm); }
.momentum-metrics dd { margin: 0; font-weight: 650; }
.momentum-metrics small { display: block; font-weight: 400; }
.momentum-history summary { cursor: pointer; color: var(--color-primary-hover); }
.momentum-track { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 10rem), 1fr)); gap: var(--space-1) var(--space-4); padding: 0; margin-block-start: var(--space-2); list-style: none; }
.momentum-track li { display: flex; flex-wrap: wrap; gap: var(--space-1) var(--space-2); font-size: var(--text-sm); }
.momentum-track time { color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.rotation-gaps { margin-block-start: var(--space-2); padding-inline-start: 1.25em; }
.rotation-history { padding-inline-start: var(--space-5); margin-block-start: var(--space-2); }
.visually-hidden { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
@container (width < 34rem) {
  .rotation-leaders { grid-template-columns: minmax(0, 1fr); }
  .rotation-leader { grid-template-columns: minmax(0, 1fr) auto; padding-block: var(--space-2); }
  .rotation-values { min-inline-size: 0; justify-content: end; }
  .leader-evidence, .leader-momentum { grid-column: 1 / -1; }
}
@media (max-width: 600px) {
  .rotation-page { padding: var(--space-3); }
}
</style>
