<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { getMinuteQuality } from '@/api/market'
import type { MinuteCoverage, MinuteQualityReport } from '@/api/market'
import { marketReadReason, marketSourceName, marketStateName, marketTime } from '@/utils/marketSource'
import DataCenterHeader from './DataCenterHeader.vue'

const reports = ref<MinuteQualityReport[]>([])
const checkedAt = ref('')
const loading = ref(false)
const error = ref('')
let revision = 0

async function load(): Promise<void> {
  const current = ++revision
  loading.value = true
  error.value = ''
  try {
    const response = await getMinuteQuality()
    if (current !== revision) return
    if (response.code !== 200 || !response.data) {
      error.value = response.msg || '分时核验失败'
      return
    }
    reports.value = response.data.reports ?? []
    checkedAt.value = response.data.checked_at ?? ''
  } catch {
    if (current === revision) error.value = '分时核验失败，请重试。'
  } finally {
    if (current === revision) loading.value = false
  }
}

function coverage(row: MinuteCoverage): string {
  if (row.expected === 0) return '无应检分钟'
  return row.coverage == null ? '—' : `${row.valid} / ${row.expected} · ${Math.round(row.coverage * 100)}%`
}

function minute(value: string): string {
  return `${value.slice(0, 2)}:${value.slice(2)}`
}

onMounted(load)
onBeforeUnmount(() => { revision++ })
</script>

<template>
  <section aria-label="分时质量">
    <DataCenterHeader title="分时质量" description="核对主要指数和持仓样本的报价、已闭合分钟及补齐结果。">
      <button type="button" class="dataset-action" :disabled="loading" @click="load">重新核验</button>
    </DataCenterHeader>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="loading" role="status">正在核验分钟数据…</p>
    <p v-else-if="!reports.length">暂无核验数据。</p>
    <p v-if="checkedAt" class="quality-meta">北京时间 · 核验于 {{ marketTime(checkedAt) }}</p>

    <article v-for="report in reports" :key="report.code" class="quality-card">
      <h3>{{ report.code }} <small>{{ report.trade_date }}</small></h3>
      <p v-if="report.quote" class="quality-meta">
        报价 {{ marketSourceName(report.quote.source) }} · {{ marketStateName(report.quote.status) }}
        <time v-if="report.quote.as_of" :datetime="report.quote.as_of"> · {{ marketTime(report.quote.as_of) }}</time>
      </p>
      <p v-if="report.status === 'suspended'" class="quality-meta">{{ marketStateName(report.status) }}</p>
      <p v-if="report.suspended_minutes" class="quality-meta">
        按深交所公告已剔除 {{ report.suspended_minutes }} 个完整停牌分钟
      </p>
      <p v-if="!report.sources">{{ marketReadReason(report.status) || '暂无分时核验结果' }}</p>
      <div v-else class="quality-table" role="region" :aria-label="`${report.code} 分时数据来源`" tabindex="0">
        <table>
          <thead><tr><th scope="col">来源</th><th scope="col">价格点覆盖</th><th scope="col">完整分钟</th>
            <th scope="col">最近分钟</th><th scope="col">价格点缺口</th>
            <th scope="col">开盘基准与盘后记录</th></tr></thead>
          <tbody>
            <tr v-for="(row, source) in report.sources" :key="source">
              <th scope="row">{{ marketSourceName(source) }}<small v-if="row.reason_code">{{ marketReadReason(row.reason_code) }}</small></th>
              <td>{{ coverage(row.price) }}</td><td>{{ coverage(row.ohlcv) }}</td>
              <td>{{ row.price.latest ? minute(row.price.latest) : '—' }}</td>
              <td>
                <details v-if="row.price.missing.length">
                  <summary>缺 {{ row.price.missing.length }} 分钟</summary>
                  <span>{{ row.price.missing.map(minute).join('、') }}</span>
                </details>
                <span v-else>—</span>
              </td>
              <td>
                <span v-if="row.opening_price != null">开盘基准 09:30 · {{ row.opening_price }}</span>
                <details v-if="row.after_close_points?.length">
                  <summary>盘后 {{ row.after_close_points.length }} 条</summary>
                  <span>{{ row.after_close_points.map(point => `${minute(point.minute)} ${point.price}`).join('、') }}</span>
                </details>
                <span v-if="row.opening_price == null && !row.after_close_points?.length">—</span>
              </td>
            </tr>
            <tr v-if="report.merged">
              <th scope="row">补齐结果</th><td>{{ coverage(report.merged.price) }}</td>
              <td>{{ coverage(report.merged.ohlcv) }}</td>
              <td>{{ report.merged.price.latest ? minute(report.merged.price.latest) : '—' }}</td>
              <td>{{ report.merged.price.missing.length }} 分钟</td><td>—</td>
            </tr>
          </tbody>
        </table>
      </div>
    </article>
  </section>
</template>

<style scoped>
.quality-card { margin-block: var(--space-3); padding: var(--space-3); border: 1px solid var(--border-color, #dce2ea); border-radius: 8px; }
.quality-card h3 { margin: 0; }
.quality-card h3 small, .quality-meta { color: var(--text-secondary, #596678); font-weight: normal; }
.quality-table { overflow: auto; max-inline-size: 100%; max-block-size: 24rem; }
table { inline-size: 100%; border-collapse: separate; border-spacing: 0; text-align: start; }
thead { position: sticky; inset-block-start: 0; background: var(--bg-primary, #fff); z-index: 1; }
th, td { padding: var(--space-2); text-align: start; border-block-end: 1px solid var(--border-color, #dce2ea); white-space: nowrap; }
tbody th { position: sticky; inset-inline-start: 0; background: var(--bg-primary, #fff); }
th small { display: block; color: var(--text-secondary, #596678); font-weight: normal; }
details span { display: block; max-inline-size: 24rem; white-space: normal; }
</style>
