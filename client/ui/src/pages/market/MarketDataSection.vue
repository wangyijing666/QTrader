<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import Card from '@/components/common/Card.vue'
import FeedCoverageList from '@/components/common/FeedCoverageList.vue'
import FundFlowPanel from '@/components/market/FundFlowPanel.vue'
import {
  getFastNews, getIndexBasis, getMarketAuction,
  type AuctionData, type FastNewsItem, type FeedCoverage, type IndexBasisData,
} from '@/api/market'
import { marketReadReason, marketSourceName, marketStateName, marketTime } from '@/utils/marketSource'

const tabs = [
  { id: 'news', label: '市场快讯' },
  { id: 'auction', label: '集合竞价' },
  { id: 'funds', label: '行业资金流' },
  { id: 'basis', label: '股指期现' },
] as const
type Tab = typeof tabs[number]['id']

const tab = ref<Tab | null>(null)
const news = ref<FastNewsItem[]>([])
const coverage = ref<FeedCoverage[]>([])
const auction = ref<AuctionData | null>(null)
const basis = ref<IndexBasisData | null>(null)
const showMatched = computed(() => auction.value?.items?.some(item => item.matched_volume != null))
const showUnmatched = computed(() => auction.value?.items?.some(item => item.unmatched_buy != null || item.unmatched_sell != null))
const auctionDate = ref('')
const contract = ref('')
const loading = ref(false)
const error = ref('')
let activeRequest = 0
onUnmounted(() => { activeRequest++ })
watch(contract, () => {
  activeRequest++
  loading.value = false
  error.value = ''
  basis.value = null
})

async function load(selected: Tab) {
  const id = ++activeRequest
  error.value = ''
  loading.value = true
  try {
    if (selected === 'news') {
      const result = await getFastNews()
      if (id !== activeRequest) return
      if (result.code !== 200 || !result.data) throw new Error(result.error || result.msg || '市场快讯读取失败')
      news.value = result.data.items ?? []
      coverage.value = result.data.coverage ?? []
    }
    if (selected === 'auction') {
      const day = auctionDate.value || undefined
      const result = await getMarketAuction(day)
      if (id !== activeRequest) return
      if (result.code !== 200 || !result.data) throw new Error(result.error || result.msg || '竞价读取失败')
      if (day && result.data.trade_date !== day) throw new Error('竞价日期与查询不符，请重新选择交易日。')
      auction.value = result.data
    }
    if (selected === 'basis') {
      const code = contract.value.trim().toUpperCase()
      if (!/^IF\d{2}(0[1-9]|1[0-2])$/.test(code)) {
        error.value = '请输入明确的 IF 合约，例如 IF2612'
        return
      }
      const result = await getIndexBasis(code)
      if (id !== activeRequest) return
      if (result.code !== 200 || !result.data) throw new Error(result.error || result.msg || '期现数据读取失败')
      if (result.data.contract !== code) throw new Error('报价合约与查询不符，请重新查询。')
      basis.value = result.data
    }
  } catch (cause: any) {
    if (id !== activeRequest) return
    const message = cause.response?.data?.error || cause.response?.data?.msg || cause.message || '数据读取失败'
    error.value = selected === 'news' && news.value.length ? `${message}。以下为上次读取的快讯。` : message
  } finally {
    if (id === activeRequest) loading.value = false
  }
}

function select(next: Tab) {
  if (tab.value === next) return
  ++activeRequest
  loading.value = false
  error.value = ''
  tab.value = next
  if (next === 'auction') auction.value = null
  if (next === 'news' || next === 'auction') void load(next)
}

function reloadAuction() {
  auction.value = null
  return load('auction')
}

function reloadBasis() {
  basis.value = null
  return load('basis')
}
</script>

<template>
  <Card title="行情与资讯">
    <nav class="feed-tools" aria-label="行情与资讯数据">
      <button v-for="item in tabs" :key="item.id" type="button"
              :aria-pressed="tab === item.id" @click="select(item.id)">{{ item.label }}</button>
    </nav>
    <p v-if="error" role="alert" class="read-error">{{ error }}</p>
    <p v-else-if="loading" role="status" class="read-meta">正在读取数据</p>

    <section v-if="tab === 'news'" aria-label="市场快讯">
      <button type="button" :disabled="loading" @click="load('news')">刷新市场快讯</button>
      <FeedCoverageList :rows="coverage" />
      <p v-if="!loading && !error && !news.length" role="status">暂无已收录市场快讯</p>
      <ul v-if="news.length" class="news-items">
        <li v-for="item in news" :key="item.url">
          <a :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.title || item.summary }}</a>
          <span class="read-meta">{{ marketSourceName(item.source) }} · 发布 {{ marketTime(item.published_at) }}
            <span v-if="item.received_at"> · 收录 {{ marketTime(item.received_at) }}</span>
          </span>
        </li>
      </ul>
    </section>

    <section v-else-if="tab === 'auction'" aria-label="开盘集合竞价">
      <div class="feed-tools">
        <label>交易日 <input v-model="auctionDate" type="date" @change="reloadAuction" /></label>
        <button type="button" :disabled="loading" @click="reloadAuction">刷新竞价</button>
      </div>
      <template v-if="auction">
        <p role="status">{{ auction.trade_date }} · {{ marketSourceName(auction.source) }} · {{ marketStateName(auction.status) }}</p>
        <FeedCoverageList :rows="auction.coverage" />
        <p v-if="auction.scope.length" class="read-meta">核验样本 {{ auction.scope.join('、') }}</p>
        <ul v-if="auction.samples?.length" class="news-items">
          <li v-for="sample in auction.samples" :key="sample.stock_code">
            {{ sample.stock_code }} · 有源时间 {{ sample.valid_timed_samples }} / {{ sample.samples }}
            · 开盘撮合时段 {{ sample.open_result_samples }} 条
            <span v-if="sample.last_source_at"> · 源时间 {{ marketTime(sample.last_source_at) }}</span>
          </li>
        </ul>
        <div v-if="auction.items?.length" class="read-table-wrap" role="region" aria-label="竞价涨幅榜" tabindex="0">
          <table class="read-table">
            <thead><tr>
              <th scope="col">证券</th><th scope="col">虚拟开盘价</th><th scope="col">竞价涨幅</th>
              <th v-if="showMatched" scope="col">匹配量</th>
              <template v-if="showUnmatched"><th scope="col">买方未匹配</th><th scope="col">卖方未匹配</th></template>
              <th scope="col">源时间</th>
            </tr></thead>
            <tbody><tr v-for="item in auction.items" :key="item.stock_code">
              <td>{{ item.stock_code }}</td><td>{{ item.auction_price }}</td><td>{{ item.change_pct }}%</td>
              <td v-if="showMatched">{{ item.matched_volume ?? '缺失' }}</td>
              <template v-if="showUnmatched">
                <td>{{ item.unmatched_buy ?? '缺失' }}</td><td>{{ item.unmatched_sell ?? '缺失' }}</td>
              </template>
              <td>{{ marketTime(item.source_at) }}</td>
            </tr></tbody>
          </table>
        </div>
      </template>
    </section>

    <FundFlowPanel v-else-if="tab === 'funds'" />

    <section v-else-if="tab === 'basis'" aria-label="股指期现基差">
      <form class="feed-tools" @submit.prevent="reloadBasis">
        <label>IF 合约 <input v-model="contract" placeholder="例如 IF2612" maxlength="6" /></label>
        <button type="submit" :disabled="loading">查询基差</button>
      </form>
      <template v-if="basis">
        <p role="status">{{ basis.basis != null ? `基差 ${basis.basis.toFixed(2)} 点` : marketReadReason(basis.reason) }}</p>
        <dl class="read-meta">
          <dt>{{ basis.contract }}</dt>
          <dd v-if="basis.future">{{ basis.future.price }} 点 · {{ marketSourceName(basis.future.source) }} · {{ marketTime(basis.future.as_of) }}</dd>
          <dd v-else>报价缺失</dd>
          <dt>沪深 300 {{ basis.spot_code }}</dt>
          <dd v-if="basis.spot">{{ basis.spot.price }} 点 · {{ marketSourceName(basis.spot.source) }} · {{ marketTime(basis.spot.as_of) }}</dd>
          <dd v-else>有效点位缺失</dd>
        </dl>
      </template>
    </section>
  </Card>
</template>

<style scoped>
.feed-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px; }
nav.feed-tools { display: grid; grid-template-columns: repeat(auto-fit, minmax(106px, 1fr)); gap: 6px; margin-bottom: 0; }
section { margin-top: 12px; font-size: 13px; line-height: 1.6; overflow-wrap: anywhere; }
button, input {
  min-height: 32px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  padding: 5px 9px;
  font: inherit;
  font-size: 13px;
  background: var(--color-surface);
  color: var(--color-text);
}
button { cursor: pointer; }
button:disabled { opacity: .6; cursor: default; }
button:hover:not(:disabled) { border-color: var(--color-primary); }
button[aria-pressed="true"] {
  font-weight: 600;
  border-color: var(--color-primary);
  background: var(--color-primary-bg);
  color: var(--color-primary-active);
}
input { width: 140px; max-width: 100%; }
.read-error { font-size: 13px; color: var(--color-danger); margin: 10px 0 0; overflow-wrap: anywhere; }
.read-meta { color: var(--color-text-muted); font-size: var(--text-xs); }
.news-items { display: grid; gap: 8px; padding-inline-start: 18px; max-height: 360px; overflow-y: auto; }
.news-items a { color: var(--color-primary-active); text-underline-offset: 3px; }
.read-meta { overflow-wrap: anywhere; line-height: 1.6; }
.news-items .read-meta { display: block; }
.read-table-wrap { max-height: 320px; overflow: auto; }
.read-table { width: 100%; border-collapse: separate; border-spacing: 0; }
.read-table th, .read-table td { padding: 7px 9px; text-align: start; white-space: nowrap; border-bottom: 1px solid var(--color-border); }
.read-table th { position: sticky; top: 0; background: var(--color-surface); }
</style>
