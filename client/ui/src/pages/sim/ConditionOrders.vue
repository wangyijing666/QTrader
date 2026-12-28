<template>
  <!-- 条件单子表（77-SPEC：挂载项展开区使用；独立组件不侵入 SimPage） -->
  <div class="cond-orders">
    <div class="cond-head">
      <b>条件单</b>
      <button class="cond-btn" :disabled="busy" @click="reload">{{ loading ? '读取中…' : '刷新' }}</button>
    </div>

    <!-- 文本条件由服务端解析，金额和股数由撮合引擎核算。 -->
    <div class="cond-add">
      <input v-model.trim="text" class="cond-input" aria-label="触发条件" :disabled="adding" placeholder="如：跌破 12.5 止损、反弹到 15.8 停利"
        @keyup.enter="add" />
      <select v-model="qtyPct" class="cond-select" aria-label="执行比例" :disabled="adding">
        <option :value="1">100%</option>
        <option :value="0.5">50%</option>
        <option :value="0.25">25%</option>
      </select>
      <button class="cond-btn primary" :disabled="!text || busy || !!loadError" @click="add">{{ adding ? '挂载中…' : '挂条件单' }}</button>
    </div>
    <div class="cond-options">
      <label><input v-model="expireEod" type="checkbox" :disabled="adding" />下次收盘到期</label>
      <span>买入按单笔预算，卖出按可卖股数。未勾选时持续有效，卸载后到期。</span>
      <span>一次输入一个价格条件，例如「升破 15 买入」。数量由执行比例设置。</span>
    </div>
    <p v-if="error || loadError" class="cond-error" role="alert">
      {{ error }} {{ loadError }} {{ loadError && orders.length ? '以下是上次结果，请刷新后再操作。' : '' }}
    </p>

    <template v-if="orders.length">
    <p class="cond-count">待触发 {{ activeCount }} 笔 · 已结束 {{ orders.length - activeCount }} 笔</p>
    <div class="cond-scroll" tabindex="0" role="region" aria-label="条件单明细">
    <table class="cond-table">
      <thead>
        <tr><th>ID</th><th>方向</th><th>类型</th><th>触发价</th><th>比例</th><th>有效期</th><th>状态</th><th>触发时报价</th><th>操作</th></tr>
      </thead>
      <tbody>
        <tr v-for="o in visibleOrders" :key="o.id">
          <td>{{ o.id }}</td>
          <td>{{ o.side === 'buy' ? '买入' : '卖出' }}</td>
          <td>{{ typeLabel(o.cond_type) }}</td>
          <td>{{ o.trigger_price }}</td>
          <td>{{ percent(o.qty_pct) }}</td>
          <td>{{ o.expire_eod ? '下次收盘' : '持续' }}</td>
          <td><span :class="['cond-badge', o.status]">{{ statusLabel(o.status) }}</span></td>
          <td>{{ o.triggered_price ?? '—' }}</td>
          <td>
            <button v-if="o.status === 'pending'" class="cond-btn ghost" :disabled="busy || !!loadError"
              :aria-label="`撤销条件单 ${o.id}`" @click="cancel(o.id)">{{ cancelling === o.id ? '撤销中…' : '撤销' }}</button>
          </td>
        </tr>
      </tbody>
    </table>
    </div>
    <Pagination :page="page" :total="orders.length" :page-size="PAGE_SIZE" @change="page = $event" />
    </template>
    <p v-else-if="loading" class="cond-empty" role="status">正在读取条件单…</p>
    <p v-else-if="!loadError" class="cond-empty">暂无条件单</p>
  </div>
</template>

<script setup lang="ts">
defineOptions({ name: 'ConditionOrders' })

/** 77-SPEC：条件单列表/挂载/撤销（数据源 /api/local/sim/condition-orders） */
import { computed, onUnmounted, ref, watch } from 'vue'
import Pagination from '@/components/common/Pagination.vue'
import { addSimConditionOrder, cancelSimConditionOrder, getSimConditionOrders } from '@/api/sim'
import type { SimConditionOrder } from '@/api/sim'

const props = defineProps<{
  stockCode: string
  mountId?: number | null
}>()

const orders = ref<SimConditionOrder[]>([])
const PAGE_SIZE = 20
const page = ref(1)
const activeCount = computed(() => orders.value.filter(order => order.status === 'pending').length)
const visibleOrders = computed(() => orders.value.slice((page.value - 1) * PAGE_SIZE, page.value * PAGE_SIZE))
const text = ref('')
let submission: { payload: string; id: string } | undefined
const qtyPct = ref(1)
const error = ref('')
const adding = ref(false)
const loading = ref(false)
const cancelling = ref<number | null>(null)
const busy = computed(() => loading.value || adding.value || cancelling.value != null)
const loadError = ref('')
const expireEod = ref(false)
let generation = 0
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 }).format

const TYPE_LABELS: Record<string, string> = {
  stop_loss: '止损', stop_profit: '止盈', breakout: '突破买', breakdown: '跌破买',
}
const STATUS_LABELS: Record<string, string> = {
  pending: '待触发', triggered: '已触发', cancelled: '已撤销', expired: '已过期',
}
const typeLabel = (t: string) => TYPE_LABELS[t] || t
const statusLabel = (s: string) => STATUS_LABELS[s] || s

function failure(e: any, message: string) {
  const body = e?.response?.data ?? e
  return body?.error || body?.msg || body?.message || message
}

async function reload() {
  const current = generation
  loading.value = true
  error.value = ''
  try {
    const r = await getSimConditionOrders('', props.mountId ?? undefined)
    if (current !== generation) return
    if (r.code !== 200 || !Array.isArray(r.data?.orders)) throw r
    orders.value = r.data.orders.filter(o => o.stock_code === props.stockCode && o.mount_id === (props.mountId ?? null))
    page.value = Math.min(page.value, Math.max(1, Math.ceil(orders.value.length / PAGE_SIZE)))
    loadError.value = ''
  } catch (e) {
    if (current === generation) loadError.value = '条件单读取失败，' + failure(e, '请刷新重试。')
  } finally {
    if (current === generation) loading.value = false
  }
}

async function add() {
  if (!text.value || busy.value || loadError.value) return
  const current = generation
  adding.value = true
  error.value = ''
  try {
    const payload = { stock_code: props.stockCode, text: text.value, qty_pct: qtyPct.value,
      mount_id: props.mountId ?? undefined, expire_eod: expireEod.value }
    const serialized = JSON.stringify(payload)
    if (submission?.payload !== serialized) {
      submission = { payload: serialized, id: crypto.randomUUID().replace(/-/g, '') }
    }
    const r = await addSimConditionOrder({ ...payload, request_id: submission.id })
    if (current !== generation) return
    if (r.code !== 200 || !r.data?.id) throw r
    submission = undefined
    text.value = ''
    await reload()
  } catch (e) {
    if (current === generation) error.value = failure(e, '挂载结果待核实，请刷新列表。')
  } finally {
    if (current === generation) adding.value = false
  }
}

async function cancel(id: number) {
  if (busy.value || loadError.value) return
  const current = generation
  cancelling.value = id
  let message = ''
  try {
    const r = await cancelSimConditionOrder(id)
    if (r.code !== 200 || !r.data?.cancelled) throw r
  } catch (e) {
    message = failure(e, '撤销结果待核实，请刷新列表。')
  }
  if (current !== generation) return
  await reload()
  if (current !== generation) return
  error.value = message
  cancelling.value = null
}

watch([() => props.stockCode, () => props.mountId], () => {
  generation++
  orders.value = []
  page.value = 1
  submission = undefined
  text.value = ''
  qtyPct.value = 1
  expireEod.value = false
  adding.value = false
  cancelling.value = null
  loadError.value = ''
  void reload()
}, { immediate: true })
onUnmounted(() => { generation++ })
</script>

<style scoped>
.cond-orders { margin-top: 8px; padding: 8px; border: 1px dashed var(--color-border); border-radius: 6px; }
.cond-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 12.5px; }
.cond-add, .cond-options { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; margin-bottom: 6px; }
.cond-options { font-size: 12px; line-height: 1.6; color: var(--color-text-secondary); }
.cond-options label { display: inline-flex; align-items: center; gap: 4px; color: var(--color-text); cursor: pointer; }
.cond-input { flex: 1; min-width: 180px; padding: 5px 8px; border: 1px solid var(--color-border); border-radius: 4px; }
.cond-select { padding: 5px 8px; border: 1px solid var(--color-border); border-radius: 4px; }
.cond-btn { padding: 5px 10px; border: 1px solid var(--color-border); border-radius: 4px; background: var(--color-surface); color: var(--color-text); cursor: pointer; font-size: 12px; }
.cond-btn.primary { background: var(--color-primary); color: #fff; border-color: var(--color-primary); }
.cond-btn.ghost { color: var(--color-danger); }
.cond-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.cond-count { margin: 4px 0; font-size: var(--text-xs); color: var(--color-text-secondary); }
.cond-scroll { max-width: 100%; overflow-x: auto; }
.cond-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.cond-table th, .cond-table td { white-space: nowrap; border-bottom: 1px solid var(--color-border); padding: 4px 6px; text-align: left; }
.cond-badge { padding: 1px 6px; border-radius: 3px; font-size: 11px; }
.cond-badge.pending { background: #fff7e6; color: var(--color-warning); }
.cond-badge.triggered { background: #e6f7ec; color: #1a7f4b; }
.cond-badge.cancelled, .cond-badge.expired { background: #f0f0f0; color: var(--color-text-secondary); }
.cond-error { color: var(--color-danger); font-size: 12px; margin: 4px 0; }
.cond-empty { color: var(--color-text-secondary); font-size: 12px; margin: 4px 0; }
</style>
