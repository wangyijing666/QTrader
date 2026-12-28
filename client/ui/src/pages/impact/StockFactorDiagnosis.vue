<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import Card from '@/components/common/Card.vue'
import { changePoints, closeValue, loadStockClose, percentile } from '@/api/closeFactors'
import { useCloseFactors } from '@/composables/useCloseFactors'

const props = defineProps<{ code: string; date?: string; version?: string; factor?: string; anchored?: boolean }>()
const { data, loading, error, refresh } = useCloseFactors(() => loadStockClose(props.code, props.date, props.version))
const stock = computed(() => data.value?.status === 'ready' ? data.value : undefined)
const focus = computed(() => stock.value?.focus.flatMap((key) => stock.value!.factors.filter((row) => row.key === key)) ?? [])
const ordered = computed(() => [...(stock.value?.factors ?? [])].sort((a, b) =>
  Number(b.key === props.factor) - Number(a.key === props.factor)))
const trend = computed(() => {
  const medium = focus.value.find((item) => item.key === 'momentum_63d')
  const reverse = focus.value.find((item) => item.key === 'reversal_5d')?.raw
  if (medium?.raw == null || reverse == null) return ''
  const mid = medium.raw > 0 ? '中期上涨' : medium.raw < 0 ? '中期回落' : '中期持平'
  const near = reverse > 0 ? '近期回调' : reverse < 0 ? '近期上涨' : '近期持平'
  const rank = medium.percentile
  return mid + '，' + near + (rank == null ? '' : ' · 63 日动量' +
    (rank === 50 ? '位于行业中位' : rank > 50 ? '高于行业中位' : '低于行业中位'))
})
const expanded = ref(false)
const panel = ref<HTMLElement>()
const rawUnits: Record<string, string> = { cny: '元', ratio: '（比率）', times: '倍', points: '点' }
watch(() => [props.code, props.date, props.version, props.factor, props.anchored], async () => {
  expanded.value = !!props.factor
  if (props.anchored) {
    await nextTick()
    panel.value?.scrollIntoView({ block: 'start' })
  }
}, { immediate: true })
</script>

<template>
  <section id="stock-factors" ref="panel" aria-labelledby="stock-factor-title" class="close-panel">
    <Card>
      <template #header><h2 id="stock-factor-title">个股因子诊断</h2></template>
      <template #extra><button type="button" class="read-button" :disabled="loading" @click="refresh">重新读取</button></template>
      <p v-if="loading" role="status">正在读取收盘因子…</p>
      <p v-else-if="error" class="error" role="alert">{{ error }}</p>
      <p v-else-if="data && data.status !== 'ready'" role="status">{{ data.trade_date }} · {{ data.reason }}</p>
      <template v-if="stock">
        <div class="context"><time>{{ stock.trade_date }}</time> 收盘 · {{ stock.industry || '行业归属待核验' }}
          <span v-if="stock.industry"> · {{ stock.industry_size }} 只行业成分</span>
        </div>
        <p v-if="trend" class="trend">{{ trend }}</p>
        <dl class="focus-grid">
          <div v-for="item in focus" :key="item.key">
            <dt>{{ item.name }}</dt>
            <dd>{{ closeValue(item.raw, item.unit) }}</dd>
            <dd class="peer">行业百分位 <b>{{ percentile(item.percentile) }}</b><template v-if="stock.industry"> · 有效 {{ item.peer_count }} 只</template></dd>
            <dd v-if="item.reason && (item.raw == null || stock.industry)" class="peer">{{ item.reason }}</dd>
          </div>
        </dl>
        <details :open="expanded" @toggle="expanded = ($event.currentTarget as HTMLDetailsElement).open">
          <summary>全部 {{ stock.factors.length }} 项因子与证据</summary>
          <p class="context">原值越高，行业百分位越高。低波动百分位越高表示越平稳，5 日反转为正表示近五日回调。</p>
          <div tabindex="0" role="region" aria-label="个股收盘因子明细" class="table-wrap">
            <table>
              <thead><tr><th scope="col">因子与公式</th><th scope="col">原值</th><th scope="col">行业百分位</th>
                <th scope="col">上日原值 / 百分位</th><th scope="col">变化（点）</th>
                <th scope="col">有效 / 行业</th><th scope="col">窗口起日</th></tr></thead>
              <tbody><tr v-for="item in ordered" :key="item.key" :class="{ selected: item.key === factor }">
                <th scope="row">{{ item.name }}<small>{{ item.formula }}</small><small v-if="item.reason">{{ item.reason }}</small></th>
                <td><details v-if="item.raw != null" class="raw"><summary :aria-label="item.name + '逐日原值'">{{ closeValue(item.raw, item.unit) }}</summary>
                  <small>{{ stock.trade_date }} · {{ item.raw }} {{ rawUnits[item.unit] }}</small>
                  <small v-if="item.previous_raw != null">{{ stock.previous_date }} · {{ item.previous_raw }} {{ rawUnits[item.unit] }}</small>
                </details><span v-else>—</span></td>
                <td>{{ percentile(item.percentile) }}</td>
                <td>{{ closeValue(item.previous_raw, item.unit) }} / {{ percentile(item.previous_percentile) }}</td>
                <td>{{ changePoints(item.delta) }}</td><td>{{ item.peer_count }} / {{ stock.industry_size }}</td>
                <td>{{ item.window_start || '窗口不足' }}<small>需 {{ item.window_days }} 根</small></td>
              </tr></tbody>
            </table>
          </div>
          <p class="context">窗口截至 {{ stock.trade_date }} · 上一交易日 {{ stock.previous_date }}{{ stock.previous_version ? '' : stock.previous_issue || ' 尚未归档' }} · 连续成交 {{ stock.bar_count }} 日</p>
          <p class="context">通达信前复权 · 行业归档 {{ stock.industry_version }} · 输入版本 <code>{{ stock.input_version }}</code></p>
        </details>
      </template>
    </Card>
  </section>
</template>

<style scoped src="./closeFactors.css"></style>
<style scoped>
.trend { margin: 10px 0; font-weight: 600; }
.close-panel { container-type: inline-size; }
.focus-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); margin: 12px 0; gap: 6px 16px; }
@container (min-width: 740px) { .focus-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
@container (max-width: 350px) { .focus-grid { grid-template-columns: 1fr; } }
.focus-grid > div { border-block-start: 1px solid var(--color-border); padding: 8px 0; }
dt { color: var(--color-text-secondary); font-size: var(--text-sm); }
dd { margin: 3px 0; font-size: 1.2rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.peer { font-weight: 400; font-size: var(--text-sm); color: var(--color-text-secondary); }
.selected > * { background: var(--color-surface-hover); }
tbody th small { white-space: normal; min-inline-size: 13em; }
.raw summary { margin-inline-start: auto; padding: 2px; }
</style>
