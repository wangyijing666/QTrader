<script setup lang="ts">
import { computed, nextTick, onActivated, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import Card from '@/components/common/Card.vue'
import { changePoints, closeValue, loadWatchClose, percentile, type WatchChange } from '@/api/closeFactors'
import { useCloseFactors } from '@/composables/useCloseFactors'

const props = defineProps<{ codes: string[] }>()
const membership = computed(() => props.codes.join(','))
const { data, loading, error, refresh } = useCloseFactors(() => membership.value ? loadWatchClose() : undefined)
const report = computed(() => data.value?.status === 'ready' ? data.value : undefined)
const all = ref(false)
const panel = ref<HTMLElement>()
const visible = computed(() => all.value ? report.value?.rows : report.value?.rows.slice(0, 5))
async function followAnchor() {
  if (window.location.hash === '#watchlist-factors') {
    await nextTick()
    panel.value?.scrollIntoView({ block: 'start' })
  }
}
onMounted(followAnchor)
onActivated(followAnchor)
function evidence(row: WatchChange, key = row.key) {
  return { path: '/stock/' + row.code, query: { factor: key, factor_date: report.value!.trade_date,
    factor_version: report.value!.input_version }, hash: '#stock-factors' }
}
function changeDescription(row: WatchChange): string {
  if (row.raw === row.previous_raw) return ''
  const rising = row.raw > row.previous_raw
  if (row.key === 'average_amount_20d') return rising ? '日均成交额上升' : '日均成交额回落'
  if (row.key === 'amount_ratio_5_20d') return rising ? '短期成交相对放大' : '短期成交相对收缩'
  if (['low_natr_14d', 'low_vol_20d', 'low_annual_vol_20d', 'low_annual_vol_60d'].includes(row.key))
    return rising ? '波动降低' : '波动升高'
  if (row.key === 'reversal_5d' && row.raw * row.previous_raw < 0) return rising ? '近五日由涨转跌' : '近五日由跌转涨'
  return ''
}
</script>

<template>
  <section id="watchlist-factors" ref="panel" class="close-panel" aria-labelledby="watch-change-title">
    <Card>
      <template #header><h2 id="watch-change-title">自选股变化</h2></template>
      <template #extra><button v-if="codes.length" type="button" class="read-button" :disabled="loading" @click="refresh">重新读取</button></template>
      <p v-if="!codes.length" class="context">加入自选后，可在这里比较相邻收盘日的因子变化。</p>
      <p v-else-if="loading" role="status">正在读取自选股收盘变化…</p>
      <p v-else-if="error" class="error" role="alert">{{ error }}</p>
      <p v-else-if="data && data.status !== 'ready'" role="status">{{ data.trade_date }} · {{ data.reason }}</p>
      <template v-if="report && codes.length">
        <p class="context"><time>{{ report.previous_date }}</time> 至 <time>{{ report.trade_date }}</time> 收盘 · 可比较 {{ report.compared_count }} / {{ report.total }} 只</p>
        <p v-if="!report.previous_version" role="status">{{ report.previous_issue || '前一交易日尚无归档，暂时无法比较。' }}</p>
        <p v-else-if="!report.rows.length" role="status">{{ report.compared_count ? '可比较股票的行业百分位均无变化。' : '两天没有可比较的行业百分位。' }}</p>
        <template v-else>
          <p class="sort-note">按行业百分位变动幅度排序，每只股票取 17 项中变化最大的一项。</p>
          <div tabindex="0" role="region" aria-label="自选股收盘变化排名" class="table-wrap">
            <table>
              <thead><tr><th scope="col">股票</th><th scope="col">变化最大的因子</th><th scope="col">变化（点）</th>
                <th scope="col">行业百分位</th><th scope="col">上日 → 当日原值</th></tr></thead>
              <tbody><tr v-for="row in visible" :key="row.code">
                <th scope="row"><RouterLink :to="evidence(row)" :aria-label="'查看' + (row.name || row.code) + '的因子证据'">{{ row.name || row.code }}</RouterLink>
                  <small>{{ row.code }} · {{ row.industry }}</small></th>
                <td>{{ row.factor_name }}<small v-if="changeDescription(row)">{{ changeDescription(row) }}</small>
                  <details v-if="row.momentum_declining && row.momentum_path" class="momentum-path">
                    <summary>63 日动量排名连续两日回落</summary>
                    <small v-for="(value, i) in row.momentum_path" :key="i">{{ [report.earlier_date, report.previous_date, report.trade_date][i] }} · 百分位 {{ percentile(value) }}</small>
                    <RouterLink :to="evidence(row, 'momentum_63d')">查看动量证据</RouterLink>
                  </details>
                </td>
                <td class="delta">{{ changePoints(row.delta) }}</td>
                <td>{{ percentile(row.previous_percentile) }} → {{ percentile(row.percentile) }}</td>
                <td>{{ closeValue(row.previous_raw, row.unit) }} → {{ closeValue(row.raw, row.unit) }}</td>
              </tr></tbody>
            </table>
          </div>
          <button v-if="report.rows.length > 5" type="button" class="more" :aria-expanded="all" @click="all = !all">
            {{ all ? '收起至前 5 只' : '查看全部 ' + report.rows.length + ' 只' }}
          </button>
        </template>
        <details v-if="report.gaps.length">
          <summary>查看 {{ report.gaps.length }} 只股票的比较缺口</summary>
          <ul><li v-for="gap in report.gaps" :key="gap.code">{{ gap.code }} · {{ gap.reason }}</li></ul>
        </details>
      </template>
    </Card>
  </section>
</template>

<style scoped src="./closeFactors.css"></style>
<style scoped>
.sort-note { margin: 6px 0; font-size: var(--text-sm); }
.delta { font-weight: 650; }
.more { margin-block-start: 8px; }
.momentum-path { font-size: var(--text-sm); }
</style>
