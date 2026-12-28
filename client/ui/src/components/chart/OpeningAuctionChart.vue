<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import * as echarts from 'echarts'
import { getStockAuction, type AuctionPoint, type StockAuctionData } from '@/api/market'
import { marketSourceName } from '@/utils/marketSource'
import { normalizeStockCode } from '@/utils/stockCode'

const props = defineProps<{ code: string }>()
const report = ref<StockAuctionData | null>(null)
const loading = ref(true)
const failed = ref(false)
const container = ref<HTMLDivElement>()
const priceFormat = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 3 })
const referenceColor = '#267790'
const matchColor = '#a86816'
let chart: echarts.ECharts | null = null

const reference = computed(() => {
  const points = report.value?.points
  return points?.[points.length - 1]
})
const opening = computed(() => report.value?.opening_match)
const hasData = computed(() => Boolean(reference.value || opening.value))
const message = computed(() => {
  if (failed.value) return '竞价数据读取失败'
  if (loading.value) return '正在读取竞价数据…'
  switch (report.value?.status) {
    case 'waiting': return '等待有效竞价数据'
    case 'source_unavailable': return '国金 QMT 当前不可用'
    case 'unsupported': return '当前证券暂无竞价数据接入'
    default: return '该日暂无已采集的竞价记录'
  }
})

function elapsed(point: AuctionPoint): number {
  const [hour, minute, second] = point.source_at.slice(11, 19).split(':').map(Number)
  return ((hour - 9) * 60 + minute - 15) * 60 + second
}

function formatAxis(seconds: number): string {
  return '09:' + String(15 + Math.floor(seconds / 60)).padStart(2, '0')
}

function render(): void {
  const data = report.value
  if (!chart || !data) return
  const points = data.points.map(point => [elapsed(point), point.price])
  const matched = data.opening_match
  const end = matched ? Math.max(600, elapsed(matched)) : 600
  chart.setOption({
    animation: false,
    grid: { left: 66, right: 18, top: 9, bottom: 24 },
    xAxis: { type: 'value', min: 0, max: end, interval: 120,
      axisLabel: { formatter: formatAxis, hideOverlap: true }, splitLine: { show: false } },
    yAxis: { type: 'value', scale: true, splitNumber: 3, axisLabel: { formatter: priceFormat.format } },
    tooltip: {
      trigger: 'item',
      confine: true,
      formatter: (params: unknown) => {
        const item = (Array.isArray(params) ? params[0] : params) as { value?: unknown; seriesName: string } | undefined
        if (!item || !Array.isArray(item.value)) return ''
        const [time, price] = item.value as [number, number]
        const seconds = String(time % 60).padStart(2, '0')
        return item.seriesName + ' ' + formatAxis(time) + ':' + seconds + '<br>' + priceFormat.format(price) + ' 元'
      },
    },
    series: [
      { name: '盘前参考价', type: 'line', data: points, symbol: 'circle', symbolSize: 3, showSymbol: true,
        lineStyle: { width: 1.5, color: referenceColor }, itemStyle: { color: referenceColor } },
      { name: '开盘撮合价', type: 'scatter', data: matched ? [[elapsed(matched), matched.price]] : [],
        symbol: 'diamond', symbolSize: 9, itemStyle: { color: matchColor } },
    ],
  }, true)
}

watch(() => props.code, (rawCode, _, onCleanup) => {
  const code = normalizeStockCode(rawCode)
  let current = true
  let timer: ReturnType<typeof setTimeout> | undefined
  onCleanup(() => {
    current = false
    clearTimeout(timer)
  })
  report.value = null
  failed.value = false
  loading.value = Boolean(code)
  if (!code) return

  async function load(): Promise<void> {
    try {
      const response = await getStockAuction(code)
      if (!current) return
      const data = response.data
      if (response.code !== 200 || data?.code !== code) {
        failed.value = true
        return
      }
      report.value = data
      failed.value = false
      if (data.refresh_after_seconds != null && data.refresh_after_seconds > 0) {
        timer = setTimeout(load, data.refresh_after_seconds * 1000)
      }
    } catch {
      if (current) failed.value = true
    } finally {
      if (current) loading.value = false
    }
  }
  void load()
}, { immediate: true })

watch(container, (element, _, onCleanup) => {
  if (!element) return
  const plot = echarts.init(element, undefined, { renderer: 'canvas' })
  chart = plot
  const observer = new ResizeObserver(() => plot.resize())
  observer.observe(element)
  onCleanup(() => {
    observer.disconnect()
    plot.dispose()
    chart = null
  })
  render()
}, { flush: 'post' })
watch(report, render, { flush: 'post' })
</script>

<template>
  <figure class="opening-auction">
    <figcaption class="auction-heading">
      <h3>开盘集合竞价</h3>
      <span>09:15–09:25</span>
      <time v-if="report" :datetime="report.trade_date">{{ report.trade_date }}</time>
      <span v-if="hasData">{{ marketSourceName(report?.source) }}</span>
    </figcaption>
    <template v-if="hasData">
      <div class="auction-values">
        <span v-if="reference" class="auction-reference">盘前参考 {{ priceFormat.format(reference.price) }} 元</span>
        <span v-if="opening" class="auction-match">开盘撮合 {{ priceFormat.format(opening.price) }} 元</span>
      </div>
      <div ref="container" class="auction-plot" role="img" aria-label="盘前参考价与开盘撮合价走势图"></div>
      <details>
        <summary>竞价记录</summary>
        <div class="auction-records">
          <table aria-label="竞价价格与源时间">
            <thead><tr><th scope="col">源时间</th><th scope="col">阶段</th><th scope="col">价格（元）</th></tr></thead>
            <tbody>
              <tr v-for="point in report?.points" :key="point.source_at">
                <td><time :datetime="point.source_at">{{ point.source_at.slice(11, 19) }}</time></td>
                <td>盘前参考</td><td>{{ priceFormat.format(point.price) }}</td>
              </tr>
              <tr v-if="opening">
                <td><time :datetime="opening.source_at">{{ opening.source_at.slice(11, 19) }}</time></td>
                <td>开盘撮合</td><td>{{ priceFormat.format(opening.price) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
    </template>
    <p v-if="!hasData || failed" class="auction-state" :role="failed ? 'status' : undefined">{{ message }}</p>
  </figure>
</template>

<style scoped>
.opening-auction {
  margin: 0 0 12px;
  min-width: 0;
  padding: 8px 10px;
  background: var(--bg-secondary, #f6f8fa);
  border: 1px solid var(--color-border, #dce2ea);
  border-inline-start: 3px solid #267790;
  border-radius: 6px;
  color: var(--color-text-secondary, #556275);
  font-size: 12px;
}
.auction-heading, .auction-values { display: flex; flex-wrap: wrap; column-gap: 12px; row-gap: 3px; align-items: baseline; }
.auction-heading h3 { margin: 0; color: var(--color-text, #233044); font-size: 13px; }
.auction-values { margin-top: 4px; font-variant-numeric: tabular-nums; }
.auction-reference::before, .auction-match::before {
  display: inline-block; margin-inline-end: 5px; inline-size: 7px; block-size: 7px; content: '';
}
.auction-reference::before { border-radius: 50%; background: #267790; }
.auction-match::before { transform: rotate(45deg); background: #a86816; }
.auction-plot { block-size: 120px; inline-size: 100%; }
.auction-state { margin: 5px 0 0; }
summary { width: fit-content; min-block-size: 24px; line-height: 24px; cursor: pointer; }
.auction-records { max-block-size: 10rem; overflow: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 3px 8px; text-align: start; font-variant-numeric: tabular-nums; }
</style>
