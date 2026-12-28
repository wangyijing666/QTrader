<script setup lang="ts">
/**
 * 交易计划触发提醒弹窗（29-SPEC）— 全局挂载于 AppLayout，任何页面可见
 * 展示：类型徽标（止盈绿/止损红/加仓橙）+ 股票 + 条件原文 + 目标价 vs 现价 + 计划建议
 * 按钮：「知道了」关闭 / 「查看详情」跳个股页
 */
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { useAlertStore } from '@/stores/alert'
import { normalizeStockCode } from '@/utils/stockCode'
import Modal from '@/components/common/Modal.vue'

const alertStore = useAlertStore()
const router = useRouter()
const current = computed(() => alertStore.current())

const batch = computed(() => {
  const first = current.value
  if (!first) return []
  if (!first.fired_at || first.trigger_type === 'tactics') return [first]
  return alertStore.queue.filter(row => row.trigger_type !== 'tactics' &&
    row.stock_code === first.stock_code && row.fired_at === first.fired_at)
})

const TYPE_META: Record<string, { label: string; color: string }> = {
  take_profit: { label: '止盈', color: '#167044' },
  stop_loss: { label: '止损', color: '#b42318' },
  add_plan: { label: '加仓', color: '#914b08' },
  tactics: { label: '盘中强弱', color: '#215ea3' },
}

const isTactics = computed(() => current.value?.trigger_type === 'tactics')
const modalTitle = computed(() => (isTactics.value ? '盘中提醒（参考）' : '交易计划提醒'))

function known() {
  if (batch.value.length) void alertStore.dismiss(batch.value.map(row => row.alert_id))
}

function detail() {
  if (!current.value) return
  // 告警数据来自后端 MySQL（已是 600519.SH 格式）：仍统一走 normalizeStockCode
  // 校验/大写，避免无法识别的代码跳到空白详情页（六轮审查 P1-7）。
  const stockCode = normalizeStockCode(current.value.stock_code)
  known()
  if (!stockCode) return
  router.push({ path: `/stock/${encodeURIComponent(stockCode)}` })
}
</script>

<template>
  <div v-if="alertStore.historyError || alertStore.ackError" class="alert-failure" role="alert">
    <div v-if="alertStore.historyError">
      {{ alertStore.historyError }} <button type="button" @click="alertStore.fetchHistory">重新读取</button>
    </div>
    <div v-if="alertStore.ackError">
      {{ alertStore.ackError }}
      <button type="button" :disabled="alertStore.retrying" @click="alertStore.retryAcknowledgements">重试保存</button>
    </div>
  </div>
  <Modal :show="!!current" @update:show="known" :title="modalTitle">
    <div v-if="current" class="plan-alert">
      <div class="alert-head">
        <span class="alert-stock">{{ current.stock_code }}<template v-if="current.stock_name"> {{ current.stock_name }}</template></span>
        <span v-if="batch.length > 1" class="alert-count">同批 {{ batch.length }} 项</span>
        <time v-if="current.fired_at" class="alert-time">{{ current.fired_at.replace('T', ' ') }}</time>
      </div>
      <section v-for="item in batch" :key="item.alert_id" class="alert-row">
        <div class="alert-condition">
          <span class="alert-type" :style="{ background: TYPE_META[item.trigger_type]?.color }">
            {{ item.label || TYPE_META[item.trigger_type]?.label || '提醒' }}
          </span>
          <span class="alert-cond">{{ item.trigger_text }}</span>
        </div>
        <div class="alert-prices">
          <span v-if="!isTactics">目标价 <b>{{ item.price ?? '—' }}</b></span>
          <span>触发时价格 <b :style="{ color: TYPE_META[item.trigger_type]?.color }">{{ item.last_price ?? '—' }}</b></span>
        </div>
        <div v-if="item.plan_action" class="alert-line">
          {{ isTactics ? '提示' : '计划建议' }}：{{ item.plan_action }}
        </div>
      </section>
      <div class="alert-actions">
        <button class="alert-btn primary" @click="known">知道了</button>
        <button class="alert-btn secondary" @click="detail">查看详情</button>
      </div>
    </div>
  </Modal>
</template>

<style scoped>
.alert-failure {
  flex: none;
  margin: 4px 12px;
  padding: 6px 10px;
  overflow-wrap: anywhere;
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  border-left: 3px solid var(--color-warning);
  color: var(--color-warning);
  box-shadow: var(--shadow-md);
  font-size: var(--text-sm);
  line-height: 1.6;
}
.alert-failure button {
  background: none;
  border: 0;
  padding: 2px 4px;
  color: var(--color-primary-hover);
  cursor: pointer;
}
.alert-failure button:disabled { cursor: wait; }
.plan-alert {
  font-size: 13px;
  color: var(--color-text-secondary);
  line-height: 1.6;
}
.alert-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.alert-count { font-size: var(--text-xs); color: var(--color-text-secondary); }
.alert-row { line-height: 1.6; overflow-wrap: anywhere; }
.alert-row + .alert-row { padding-top: 10px; border-top: 1px solid var(--color-border); }
.alert-type {
  flex: none;
  padding: 1px 8px;
  border-radius: 4px;
  color: #fff;
  font-weight: 600;
  font-size: 12px;
}
.alert-stock {
  font-weight: 600;
  color: var(--color-text);
  font-size: 14px;
}
.alert-time {
  margin-left: auto;
  white-space: nowrap;
  font-size: 12px;
  color: var(--color-text-secondary);
}
.alert-line {
  margin-bottom: 6px;
}
.alert-condition { display: flex; align-items: baseline; gap: 8px; margin-bottom: 6px; }
.alert-cond { font-weight: 500; }
.alert-prices {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 20px;
  font-variant-numeric: tabular-nums;
  margin-bottom: 8px;
}
.alert-prices b {
  color: var(--color-text);
}
.alert-actions {
  display: flex;
  gap: 8px;
  margin-top: 12px;
}
.alert-btn {
  padding: 7px 18px;
  border: none;
  border-radius: var(--radius-md);
  font-size: 13px;
  cursor: pointer;
}
.alert-btn.primary {
  background: var(--color-primary);
  color: #fff;
}
.alert-btn.primary:hover {
  background: var(--color-primary-hover);
}
.alert-btn.secondary {
  background: var(--color-surface-hover);
  color: var(--color-text-secondary);
  border: 1px solid var(--color-border);
}
.alert-btn.secondary:hover {
  background: var(--color-border);
  color: var(--color-text);
}
</style>
