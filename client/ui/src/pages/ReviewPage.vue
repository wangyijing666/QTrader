<script setup lang="ts">
import { computed, onActivated, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { getReviewReport, runReview } from '@/api/reviews'
import type { ReviewArchive, ReviewCoverage, ReviewRotationBoard } from '@/api/reviews'
import type { ReportMetric } from '@/api/brief'
import Card from '@/components/common/Card.vue'

const props = defineProps<{ reportDate?: string }>()
const router = useRouter()
const selected = ref('')
const archived = ref<ReviewArchive | null>(null)
const preview = ref<ReviewArchive | null>(null)
const loading = ref(false)
const running = ref(false)
const error = ref('')
let revision = 0
let activated = false

const display = computed(() => preview.value || archived.value)
const report = computed(() => display.value?.report)
const market = computed(() => report.value?.sections?.market)
const rotation = computed(() => report.value?.sections?.rotation)
const brief = computed(() => report.value?.sections?.brief_check)
const events = computed(() => report.value?.sections?.events)
const afterClose = computed(() => (events.value?.data?.items ?? [])
  .flatMap(item => item.disclosures.filter(doc => doc.timing === 'post_close').map(doc => ({ ...doc, code: item.code, name: item.name })))
  .sort((a, b) => (a.published_at ?? '').localeCompare(b.published_at ?? '')))
const marketStatus = computed(() => {
  if (loading.value) return '正在读取同日复盘'
  if (running.value) return '正在核验核心证据'
  if (!display.value) return ''
  return {
    archived: '已归档', legacy: '旧版公开行情归档', not_archived: '尚无归档',
    read_failed: '读取失败', preview: '重算预览', unavailable: '暂不可用', waiting: '等待核心证据',
  }[display.value.status]
})

const groupLabels: Record<string, string> = { industry: '行业', concept: '重点概念' }
const checkLabels = { met: '满足', not_met: '未满足', insufficient: '证据不足' }

async function reload(day: string): Promise<void> {
  const current = ++revision
  selected.value = day
  archived.value = null
  preview.value = null
  loading.value = true
  error.value = ''
  try {
    const response = await getReviewReport(day)
    const result = response.data
    if (response.code !== 200 || !result || (day && result.trade_date !== day)) {
      throw new Error(response.msg || '未取得所选交易日的复盘')
    }
    if (current !== revision) return
    archived.value = result
    selected.value = result.trade_date
  } catch (cause) {
    if (current === revision) error.value = cause instanceof Error ? cause.message : '复盘读取失败'
  } finally {
    if (current === revision) loading.value = false
  }
}

function changeDate(): void {
  const day = selected.value
  void router.replace({ path: '/review', query: day ? { date: day } : {} })
}

async function generate(): Promise<void> {
  const day = selected.value
  if (!day || running.value) return
  const current = revision
  running.value = true
  error.value = ''
  try {
    const response = await runReview(day)
    const result = response.data
    if (response.code !== 200 || !result || result.trade_date !== day) {
      throw new Error(response.msg || '复盘生成失败')
    }
    if (current !== revision) return
    if (result.status === 'preview') preview.value = result
    else {
      archived.value = result
      preview.value = null
    }
  } catch (cause) {
    if (current === revision) error.value = cause instanceof Error ? cause.message : '复盘生成失败'
  } finally {
    running.value = false
  }
}

function number(value: number | null | undefined, suffix: string): string {
  if (value == null) return '待核验'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}${suffix}`
}

function money(value?: number | null): string {
  return value == null ? '待核验' : `${(value / 1e8).toLocaleString('zh-CN', { maximumFractionDigits: 2 })} 亿元`
}

function coverageText(coverage?: ReviewCoverage): string {
  if (coverage?.observed_board_count != null && coverage.board_count != null) {
    return `${coverage.observed_board_count}/${coverage.board_count}`
  }
  if (coverage?.ranked_count != null && coverage.board_count != null) {
    return `${coverage.ranked_count}/${coverage.board_count}`
  }
  return coverage?.count == null ? '待核验' : `${coverage.count}/${coverage.baseline ?? 0}`
}

function breadthText(metric?: ReportMetric): string {
  if (metric?.value == null) return '待核验'
  return `${metric.value.toFixed(2)}%（${metric.valid}/${metric.candidates} 只有效）`
}

function lastBreadth(points?: ReportMetric[]): ReportMetric | undefined {
  return points?.[points.length - 1]
}

function highlights(rows: ReviewRotationBoard[]): ReviewRotationBoard[] {
  return rows.filter(row => row.signals.length > 0 || row.windows.some(window => window.price_rank === 1)).slice(0, 4)
}

watch(() => props.reportDate, value => { void reload(value || '') }, { immediate: true })
onActivated(() => {
  if (activated) void reload(props.reportDate || '')
  activated = true
})
</script>

<template>
  <div class="review-page">
    <header class="page-header">
      <h2 class="page-title">盘后复盘</h2>
      <div class="actions">
        <label>交易日 <input v-model="selected" type="date" @change="changeDate"></label>
        <button class="btn" type="button" :disabled="loading || running" @click="reload(selected)">刷新</button>
        <button class="btn" type="button" data-testid="generate-review" :disabled="!selected || loading || running"
                @click="generate">{{ running ? '核验中' : '生成复盘' }}</button>
      </div>
    </header>
    <p class="review-status" role="status">
      {{ marketStatus }}
      <template v-if="report?.mode === 'historical_recalculation'"> · 历史重算</template>
      <template v-if="report?.generated_at"> · {{ report.generated_at.replace('T', ' ').slice(0, 19) }}（北京时间）</template>
      <template v-if="display?.status === 'unavailable' && display.reason"> · {{ display.reason }}</template>
    </p>
    <p v-if="error" class="review-error" role="alert">{{ error }}</p>
    <button v-if="preview" class="btn" type="button" @click="preview = null">返回原归档</button>

    <Card v-if="report?.pending?.length" title="出稿进度">
      <ul>
        <li v-for="gap in report.pending" :key="gap.reason">
          {{ gap.reason }} <span v-if="Object.keys(gap.coverage).length">（{{ coverageText(gap.coverage) }}）</span>
        </li>
      </ul>
    </Card>

    <Card v-if="market" title="收盘市场">
      <dl v-if="market.data" class="market-metrics">
        <div><dt>沪深 300 · 1 日</dt><dd>{{ number(market.data.r1?.value, '%') }}</dd></div>
        <div><dt>沪深 300 · 5 日</dt><dd>{{ number(market.data.r5?.value, '%') }}</dd></div>
        <div><dt>{{ lastBreadth(market.data.breadth)?.representative === false ? '样本上涨占比' : 'A 股上涨占比' }}</dt>
          <dd>{{ breadthText(lastBreadth(market.data.breadth)) }}</dd></div>
        <div><dt>A 股成交额</dt><dd>{{ money(market.data.amount?.value) }}</dd></div>
        <div><dt>同样本量能</dt><dd>{{ market.data.turnover_ratio?.value == null ? '待核验' : market.data.turnover_ratio.value.toFixed(2) + ' 倍' }}</dd></div>
      </dl>
      <p v-if="market.previous && report?.baseline_as_of">
        前一交易日 {{ report.baseline_as_of }} · 沪深 300 {{ number(market.previous.r1?.value, '%') }}
        · 上涨占比 {{ breadthText(lastBreadth(market.previous.breadth)) }}
      </p>
      <p v-if="market.reason">{{ market.reason }}</p>
      <ul v-if="market.indices?.length">
        <li v-for="index in market.indices" :key="index.code">{{ index.name }} {{ number(index.change_pct, '%') }}</li>
      </ul>
    </Card>

    <Card v-if="rotation" title="行业与重点概念轮动">
      <p v-if="rotation.reason">{{ rotation.reason }}</p>
      <section v-for="(group, key) in rotation.data?.groups" :key="key" class="rotation-group">
        <h4>{{ groupLabels[key] }}</h4>
        <p>1 日收益 {{ coverageText(group.returns['1']?.coverage) }} · 5 日收益 {{ coverageText(group.returns['5']?.coverage) }}
          · 当日资金 {{ coverageText(group.funding['1']?.coverage) }} · 5 日资金 {{ coverageText(group.funding['5']?.coverage) }}</p>
        <ul v-if="highlights(group.rows).length">
          <li v-for="row in highlights(group.rows)" :key="row.board_id">
            {{ row.name }} <span v-if="row.state_label"> · {{ row.state_label }}</span>
            <span v-if="row.state_streak?.days"> · 连续{{ row.state_streak.lower_bound ? '至少' : '' }} {{ row.state_streak.days }} 日</span>
            <span v-for="item in row.windows" :key="item.sessions">
              · {{ item.sessions }} 日 {{ number(item.return_pct, '%') }}，主力净额 {{ money(item.net_inflow_cny) }}<template v-if="item.price_flow">（价资{{ item.price_flow }}）</template>
            </span>
          </li>
        </ul>
        <details v-if="group.rows.length">
          <summary>查看 {{ group.rows.length }} 个板块的证据</summary>
          <div class="table-scroll">
            <table>
              <thead><tr><th scope="col">板块</th><th scope="col">窗口</th><th scope="col">收益 / 超额</th>
                <th scope="col">主力净额</th><th scope="col">广度</th><th scope="col">价资</th></tr></thead>
              <tbody>
                <template v-for="row in group.rows" :key="row.board_id">
                  <tr v-for="item in row.windows" :key="item.sessions">
                    <th scope="row"><a v-if="item.evidence_link" :href="item.evidence_link">{{ row.name }}</a><span v-else>{{ row.name }}</span></th>
                    <td>{{ item.sessions }} 日</td>
                    <td>{{ number(item.return_pct, '%') }} / {{ number(item.excess_pp, ' 个百分点') }}</td>
                    <td>{{ money(item.net_inflow_cny) }}（{{ item.fund_observed_sessions }}/{{ item.sessions }} 日）</td>
                    <td>{{ number(item.breadth_pct, '%') }}<template v-if="item.valid_count != null">（{{ item.valid_count }}/{{ item.candidate_count }}）</template></td>
                    <td>{{ item.price_flow || '待核验' }}</td>
                  </tr>
                </template>
              </tbody>
            </table>
          </div>
        </details>
      </section>
    </Card>

    <Card v-if="brief" title="正式晨报核验">
      <p v-if="brief.reason">{{ brief.reason }}</p>
      <p v-if="brief.data?.intraday_reason">{{ brief.data.intraday_reason }}</p>
      <article v-for="item in brief.data?.items" :key="item.stage + item.board_id" class="evidence-item">
        <h4>{{ item.name }} · {{ item.stage }}</h4>
        <p>{{ item.observation }}</p>
        <ul><li v-for="check in item.checks" :key="check.label">{{ check.label }} · {{ checkLabels[check.status] }}</li></ul>
        <a v-if="item.baseline_link" :href="item.baseline_link">晨报原证据</a>
        <a v-if="item.evidence_link" :href="item.evidence_link">今日证据</a>
        <p v-if="item.intraday">盘中有效观察 {{ item.intraday.observed }} / {{ item.intraday.expected }}
          <a v-if="item.intraday_link" :href="item.intraday_link">查看 {{ item.intraday.first_slot }}–{{ item.intraday.last_slot }} 轨迹</a>
        </p>
      </article>
    </Card>

    <Card v-if="events" title="重点异动">
      <p v-if="events.reason">{{ events.reason }}</p>
      <article v-for="item in events.data?.items" :key="item.code" class="evidence-item">
        <h4>{{ item.name }} · {{ item.type }}</h4>
        <p>{{ item.source_at.slice(11, 19) }} · {{ item.source }} · 当时涨跌 {{ number(item.change_pct, '%') }}</p>
        <p>分时覆盖 {{ item.intraday.valid }}/{{ item.intraday.expected }}
          <template v-if="item.intraday.first && item.intraday.last"> · {{ item.intraday.first.slice(11, 16) }}–{{ item.intraday.last.slice(11, 16) }}</template>
        </p>
        <ul v-if="item.disclosures.some(doc => doc.timing !== 'post_close')">
          <li v-for="doc in item.disclosures.filter(doc => doc.timing !== 'post_close')" :key="doc.url">
            <a :href="doc.url" target="_blank" rel="noopener">{{ doc.title }}</a>
            · {{ doc.published_at?.slice(11, 19) || '发布时间待核验' }}
          </li>
        </ul>
      </article>
    </Card>

    <Card v-if="afterClose.length" title="盘后新增公告">
      <ul><li v-for="doc in afterClose" :key="doc.code + doc.url">
        {{ doc.published_at?.slice(11, 19) }} · {{ doc.name }} · <a :href="doc.url" target="_blank" rel="noopener">{{ doc.title }}</a>
      </li></ul>
    </Card>
  </div>
</template>

<style scoped>
.review-page { padding: var(--space-4) var(--space-5); height: 100%; overflow: auto; }
.page-header, .actions { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.page-header { justify-content: space-between; }
.page-title { margin: 0; }
.actions input { margin-left: 6px; font: inherit; }
.review-status { min-height: 1.5em; }
.review-error { color: var(--color-danger, #b42318); }
.market-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(144px, 1fr)); gap: 12px; margin: 0; }
.market-metrics dd { margin: 4px 0 0; font-weight: 650; font-variant-numeric: tabular-nums; }
.rotation-group + .rotation-group, .evidence-item + .evidence-item { margin-top: 12px; }
.rotation-group h4, .evidence-item h4 { margin: 0 0 6px; }
.evidence-item a + a { margin-left: 12px; }
.table-scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; }
th, td { padding: 6px 10px; text-align: left; white-space: nowrap; border-bottom: 1px solid var(--border-color, #ddd); }
</style>
