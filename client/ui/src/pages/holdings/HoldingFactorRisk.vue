<script setup lang="ts">
import { computed, nextTick, onActivated, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Card from '@/components/common/Card.vue'
import { closeValue, factorStockLink, loadHoldingRisk, percentile, type RiskKey } from '@/api/closeFactors'
import { useCloseFactors } from '@/composables/useCloseFactors'
import type { Position } from '@/types'

const props = defineProps<{ positions?: Pick<Position, 'stock_code' | 'volume' | 'market_value'>[]; portfolioDate?: string }>()
const route = useRoute()
const router = useRouter()
const day = computed(() => typeof route.query.risk_date === 'string' ? route.query.risk_date : undefined)
const version = computed(() => typeof route.query.risk_version === 'string' ? route.query.risk_version : undefined)
const { data, error, loading, refresh } = useCloseFactors(() => loadHoldingRisk(day.value, version.value))
const portfolio = computed(() => props.positions && JSON.stringify([props.portfolioDate,
  props.positions.map(p => [p.stock_code, p.volume, p.market_value]).sort((a, b) => String(a[0]).localeCompare(String(b[0])))]))
watch(portfolio, (_next, previous) => { if (previous !== undefined && !day.value) refresh() })
const report = computed(() => data.value?.status === 'ready' ? data.value : undefined)
const panel = ref<HTMLElement>()
async function followAnchor() {
  if (route.hash === '#holding-risk') {
    await nextTick()
    panel.value?.scrollIntoView?.({ block: 'start' })
  }
}
onMounted(followAnchor)
onActivated(followAnchor)
const expanded = ref<Partial<Record<RiskKey, boolean>>>({})
const labels = { low_natr_14d: '高波动', average_amount_20d: '低成交额' }
const states = { available: '', empty: '已核验空仓', no_a_share: '持仓中没有 A 股',
  market_value_unverified: '持仓市值缺证，无法确定权重', security_type_unverified: '持仓中有未核验证券类型，无法确定权重' }
const currency = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
function yuan(value: number | null): string { return value == null ? '—' : currency.format(value) + ' 元' }
function selectDay(value?: string) {
  void router.replace({ query: { ...route.query, risk_date: value || undefined, risk_version: undefined }, hash: '#holding-risk' })
}
</script>

<template>
  <section id="holding-risk" ref="panel" class="close-panel" aria-labelledby="holding-risk-title">
    <Card>
      <template #header><h2 id="holding-risk-title">持仓风险</h2></template>
      <template #extra><button type="button" :disabled="loading" @click="refresh">重新读取</button></template>
      <div class="scope">
        <label>盘后归档日期 <input type="date" :value="day || ''" @change="selectDay(($event.target as HTMLInputElement).value)"></label>
        <button v-if="day" type="button" data-current @click="selectDay()">回到当前持仓</button>
        <span v-else class="context">当前 QMT 持仓</span>
      </div>
      <p v-if="loading" role="status">正在读取持仓与收盘因子…</p>
      <p v-else-if="error" class="error" role="alert">{{ error }}</p>
      <p v-else-if="data && data.status !== 'ready'" role="status">{{ data.trade_date }} · {{ data.reason }}</p>
      <template v-if="report">
        <p class="context">{{ report.scope === 'archive' ? '盘后归档' : '当前持仓' }} · {{ report.source }} 读取于
          <time :datetime="report.read_at">{{ report.read_at.slice(0, 10) }} {{ report.read_at.slice(11, 19) }}</time>
          · 收盘因子 <time>{{ report.trade_date }}</time></p>
        <details v-if="report.input_version" class="context"><summary>收盘因子版本</summary>
          <code>{{ report.input_version }}</code>
          <RouterLink v-if="day && !version" :to="{ query: { ...route.query, risk_version: report.input_version }, hash: '#holding-risk' }">固定此归档</RouterLink>
        </details>
        <p v-if="report.factor_issue" role="status">{{ report.factor_issue }}</p>
        <p v-if="report.position_status !== 'available'" role="status">{{ states[report.position_status] }}
          <span v-if="report.excluded_count" class="context"> · 已排除 {{ report.excluded_count }} 只非 A 股</span></p>
        <template v-else>
          <p>A 股持仓市值 <strong>{{ yuan(report.total_value) }}</strong> · {{ report.held_count }} 只
            <span v-if="report.excluded_count" class="context"> · 已排除 {{ report.excluded_count }} 只非 A 股</span></p>
          <p class="context">14 日低区间波动或 20 日日均成交额的同行百分位 ≤ {{ report.cutoff }} 时分别计入。两项可重叠。</p>
          <div class="risk-grid">
            <section v-for="risk in report.risks" :key="risk.key" :aria-label="labels[risk.key]" class="risk">
              <h3>{{ labels[risk.key] }}</h3>
              <strong class="rate">{{ risk.exposure_pct == null ? '无法判定' : risk.exposure_pct.toFixed(2) + '%' }}</strong>
              <span v-if="risk.exposed_value != null"> · 已确认 {{ yuan(risk.exposed_value) }}</span>
              <p class="context">{{ risk.covered_count === report.held_count ? '全部覆盖' : risk.covered_count ? '部分覆盖' : '缺少有效证据' }}
                · {{ risk.covered_count }} / {{ report.held_count }} 只 · 可判定 {{ yuan(risk.covered_value) }}</p>
              <div v-if="risk.contributors.length" class="table-wrap" role="region" :aria-label="labels[risk.key] + '贡献股'" tabindex="0">
                <table><thead><tr><th scope="col">贡献股</th><th scope="col">市值 / 持仓占比</th><th scope="col">因子原值 / 同行百分位</th></tr></thead>
                  <tbody><tr v-for="row in expanded[risk.key] ? risk.contributors : risk.contributors.slice(0, 5)" :key="row.code">
                    <th scope="row"><RouterLink v-if="report.input_version" :to="factorStockLink(row.code, risk.key, report.trade_date, report.input_version)">{{ row.name || row.code }}</RouterLink>
                      <small>{{ row.code }} · {{ row.industry }}</small></th>
                    <td>{{ yuan(row.market_value) }}<small>{{ row.weight_pct.toFixed(2) }}%</small></td>
                    <td>{{ closeValue(row.raw, risk.key === 'average_amount_20d' ? 'cny' : 'ratio') }}
                      <small>{{ percentile(row.percentile) }} · {{ row.peer_count }} 只有效同行</small></td>
                  </tr></tbody></table>
              </div>
              <button v-if="risk.contributors.length > 5" type="button" :aria-expanded="!!expanded[risk.key]" @click="expanded[risk.key] = !expanded[risk.key]">
                {{ expanded[risk.key] ? '收起至前 5 只' : '查看全部 ' + risk.contributors.length + ' 只贡献股' }}
              </button>
              <details v-if="risk.gaps.length"><summary>{{ risk.gaps.length }} 只持仓缺少判定证据</summary>
                <ul><li v-for="gap in risk.gaps" :key="gap.code">{{ gap.name }} {{ gap.code }} · {{ yuan(gap.market_value) }} · {{ gap.reason }}</li></ul>
              </details>
            </section>
          </div>
        </template>
      </template>
    </Card>
  </section>
</template>

<style scoped src="../impact/closeFactors.css"></style>
<style scoped>
.scope { display: flex; flex-wrap: wrap; gap: var(--space-3); align-items: center; }
input { font: inherit; color: inherit; background: var(--color-surface); border: 1px solid var(--color-border); padding: 4px 8px; border-radius: var(--radius-sm); }
.risk-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 23rem), 1fr)); gap: var(--space-4); }
.risk { min-inline-size: 0; padding-block-start: var(--space-2); border-block-start: 1px solid var(--color-border); }
.risk h3 { margin: 0; font-size: var(--text-base); }
.rate { font-size: var(--text-xl); font-variant-numeric: tabular-nums; }
</style>
