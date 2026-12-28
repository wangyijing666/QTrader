<script setup lang="ts">
defineOptions({ name: 'OrderProposalCard' })
/**
 * 交易请求告警卡。
 *
 * 当前数据源不支持实盘交易，本卡只展示 AI 生成的交易意向和风险提示，
 * 不提供确认下单、撤销或任何交易接口调用。
 */
import { computed } from 'vue'
import type { OrderProposal } from '@/types'

const props = withDefaults(defineProps<{
  proposal: OrderProposal
  readonly?: boolean
}>(), { readonly: false })

const emit = defineEmits<{
  (e: 'resolved'): void
}>()

const isCancel = computed(() => props.proposal.alert_type === 'cancel')
const sideText = computed(() => {
  if (isCancel.value) return '撤单'
  return props.proposal.side === 'sell' ? '卖出' : '买入'
})
const stockText = computed(() => {
  if (isCancel.value) {
    return props.proposal.order_id ? `委托 ${props.proposal.order_id}` : '未指定具体委托'
  }
  const name = props.proposal.stock_name
  const code = props.proposal.stock_code || '--'
  return name ? `${name}（${code}）` : code
})
const priceText = computed(() => {
  const p = Number(props.proposal.price ?? 0)
  return p > 0 ? `¥${p.toFixed(2)}` : '市价'
})
</script>

<template>
  <section class="order-proposal-card" role="alert" aria-label="交易请求告警">
    <header class="op-head">
      <span class="op-title">交易请求告警</span>
      <span class="op-status">{{ readonly ? '历史提案' : '仅提示' }}</span>
    </header>

    <div class="op-body">
      <span class="op-side" :data-side="proposal.side">{{ sideText }}</span>
      <span class="op-stock">{{ stockText }}</span>
      <template v-if="!isCancel">
        <span class="op-qty">{{ proposal.qty }} 股</span>
        <span class="op-price">{{ priceText }}</span>
      </template>
    </div>

    <p v-if="proposal.proposal_id" class="op-id">提案 ID：{{ proposal.proposal_id }}</p>

    <p class="op-warning">
      当前系统未接入实盘交易，不会提交真实订单或撤单。请在券商客户端手动处理。
    </p>

    <div v-if="!readonly" class="op-actions">
      <button type="button" class="op-ack" @click="emit('resolved')">我知道了</button>
    </div>
  </section>
</template>

<style scoped>
.order-proposal-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  background: var(--color-surface);
  border: 1px solid var(--color-warning);
  border-radius: var(--radius-lg);
}

.op-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--text-sm);
}

.op-title {
  font-weight: 600;
}

.op-status {
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}

.op-body {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  font-size: var(--text-md);
}

.op-side {
  font-weight: 600;
  color: var(--color-danger);
}

.op-side[data-side='sell'] {
  color: var(--color-success, var(--color-text));
}

.op-stock,
.op-qty,
.op-price {
  font-family: var(--font-mono);
}

.op-id,
.op-warning {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}

.op-warning {
  color: var(--color-warning);
  font-size: var(--text-sm);
  line-height: 1.6;
}

.op-actions {
  display: flex;
  justify-content: flex-end;
}

.op-ack {
  padding: 6px 14px;
  border: 1px solid var(--color-warning);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: var(--color-text);
  font-size: var(--text-sm);
  font-family: inherit;
  cursor: pointer;
}
</style>
