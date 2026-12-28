<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import type { PlanFlowConfirm, PlanPreviewEdit, PlanConditionInput } from '@/types'

const props = defineProps<{
  confirm: PlanFlowConfirm
  busy: boolean
  error?: string
}>()

const emit = defineEmits<{
  (e: 'confirmed', preview?: PlanPreviewEdit): void
  (e: 'cancelled'): void
}>()

const ACTION_LABEL: Record<string, string> = {
  add: '加仓', hold: '持有', reduce: '减仓', stop_loss: '止损',
}
const EVIDENCE_LABEL = {
  available: '有数据', empty: '未查到记录', unavailable: '不可用', unsupported: '该标的类型未接入披露检索',
  not_approved: '无匹配审核版本', not_triggered: '审核策略未触发', insufficient_data: '策略数据不足',
}
const STRATEGY_LABEL = {
  triggered: '已触发', not_triggered: '未触发', insufficient_data: '数据不足', failed: '评估失败',
  unknown_strategy: '策略未登记', revision_mismatch: '版本未获审核',
}
const editing = ref(false)
const formError = ref('')
const groups = [
  { key: 'take_profit', label: '止盈' }, { key: 'stop_loss', label: '止损' },
  { key: 'add_plan', label: '加仓' },
] as const
type Group = typeof groups[number]['key']
const form = reactive({
  action: 'hold', confidence: 0, reason: '', risk: '', target_weight: '',
  take_profit: [] as PlanConditionInput[], stop_loss: [] as PlanConditionInput[], add_plan: [] as PlanConditionInput[],
})

function addCondition(group: Group): void {
  form[group].push({ kind: 'manual_check', condition: '', action: '', ...(group === 'add_plan' ? { type: '' } : {}) })
}

function editableConditions(group: Group): PlanConditionInput[] {
  return form[group].map(row => {
    const base = { kind: row.kind || 'manual_check', action: row.action.trim(),
      ...(group === 'add_plan' ? { type: row.type?.trim() || '' } : {}) }
    if (!base.action || (group === 'add_plan' && !base.type)) throw new Error('请填写操作及加仓类型')
    if (base.kind === 'price_threshold') {
      if (!row.direction || !row.price?.trim()) throw new Error('请填写自动提醒方向和价格')
      return { ...base, direction: row.direction, price: row.price.trim() }
    }
    if (!row.condition?.trim()) throw new Error('请填写人工核查条件')
    return { ...base, condition: row.condition.trim() }
  })
}

function resetForm(): void {
  const p = props.confirm.preview
  form.action = p.action || 'hold'
  form.confidence = Number(p.confidence || 0)
  form.reason = p.reason || ''
  form.risk = p.risk || ''
  form.target_weight = p.plan?.target_weight || ''
  for (const { key } of groups) {
    form[key] = (p.plan?.[key] || []).map(({ condition, action, kind, direction, price, type }) =>
      ({ condition, action, kind: kind || 'manual_check', direction, price, type }))
  }
  formError.value = ''
}

watch(() => props.confirm, resetForm, { immediate: true })

const titleStock = computed(() => props.confirm.stock_code || '当前持仓')

function submit(): void {
  formError.value = ''
  if (!Number.isInteger(form.confidence) || form.confidence < 0 || form.confidence > 100) {
    formError.value = '置信度必须在 0 到 100 之间'
    return
  }
  if (!form.reason.trim()) {
    formError.value = '理由不能为空'
    return
  }
  try {
    const edited: PlanPreviewEdit = {
      action: form.action as PlanPreviewEdit['action'],
      confidence: form.confidence,
      reason: form.reason.trim(),
      risk: form.risk.trim(),
      plan: {
        target_weight: form.target_weight.trim() || undefined,
        take_profit: editableConditions('take_profit'),
        stop_loss: editableConditions('stop_loss'),
        add_plan: editableConditions('add_plan'),
      },
    }
    emit('confirmed', edited)
  } catch (e: any) {
    formError.value = e.message || '修改内容格式错误'
  }
}
</script>

<template>
  <section class="plan-flow-card" role="dialog" aria-label="交易计划确认">
    <header class="pf-head">
      <div>
        <strong>{{ titleStock }} 交易计划确认</strong>
        <span class="pf-badge">TriggerFlow</span>
      </div>
      <span class="pf-code">{{ confirm.stock_code || '当前持仓' }}</span>
    </header>
    <p v-if="confirm.expires_at">确认截止：{{ confirm.expires_at.slice(0, 19).replace('T', ' ') }}（北京时间）</p>

    <details v-if="confirm.evidence" class="pf-block">
      <summary>生成依据（日线 {{ confirm.evidence.kline_date }}）</summary>
      <p>采集日期：{{ confirm.evidence.collected_on }}</p>
      <p v-for="(status, source) in confirm.evidence.statuses" :key="source">
        {{ source }}：{{ EVIDENCE_LABEL[status] }}
      </p>
      <p v-for="strategy in confirm.evidence.strategy_evaluations" :key="strategy.strategy_key"
         :title="strategy.revision">
        {{ strategy.strategy_key }}（{{ strategy.family }}）：{{ STRATEGY_LABEL[strategy.status] }}；
        审核记录 {{ strategy.review_ref }}<template v-if="strategy.observed_at">；K 线 {{ strategy.observed_at }}</template>
      </p>
      <template v-if="confirm.evidence.disclosures.length">
        <p>公告仅提供原文入口，请核查正文。</p>
        <ol class="pf-disclosures">
          <li v-for="item in confirm.evidence.disclosures" :key="item.url">
            <a :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.title }}</a>
            <span>（{{ item.date }}）</span>
          </li>
        </ol>
      </template>
      <template v-if="confirm.evidence.media_news?.length">
        <p>近期媒体索引。正文未核实，仅供人工查阅。</p>
        <ol class="pf-disclosures">
          <li v-for="(item, i) in confirm.evidence.media_news" :key="i">
            <a v-if="item.url" :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.title }}</a>
            <span v-else>{{ item.title }}（无可打开的原文入口）</span>
            <span>（{{ item.date }}<template v-if="item.source"> · {{ item.source }}</template>）</span>
          </li>
        </ol>
      </template>
    </details>

    <template v-if="!editing">
      <div class="pf-summary">
        <span class="pf-action">{{ ACTION_LABEL[confirm.preview.action] || confirm.preview.action }}</span>
        <span>置信度 {{ confirm.preview.confidence }}%</span>
        <span v-if="confirm.preview.plan?.target_weight">目标仓位 {{ confirm.preview.plan.target_weight }}</span>
      </div>
      <p><b>理由：</b>{{ confirm.preview.reason }}</p>
      <p v-if="confirm.preview.risk"><b>风险：</b>{{ confirm.preview.risk }}</p>
      <template v-for="group in groups" :key="group.key">
        <div v-if="confirm.preview.plan?.[group.key]?.length" class="pf-block">
          <b>{{ group.label }}</b>
          <div v-for="(row, i) in confirm.preview.plan[group.key]" :key="row.condition_id || i">
            {{ row.kind === 'price_threshold' ? '可自动提醒' : '需人工核查' }}：
            {{ row.type ? row.type + '：' : '' }}{{ row.condition }} → {{ row.action }}
          </div>
        </div>
      </template>
      <div class="pf-actions">
        <button class="pf-btn secondary" :disabled="busy" @click="editing = true">修改</button>
        <button class="pf-btn primary" :disabled="busy" @click="emit('confirmed')">{{ busy ? '提交中...' : '确认写入' }}</button>
        <button class="pf-btn ghost" :disabled="busy" @click="emit('cancelled')">取消</button>
      </div>
    </template>

    <template v-else>
      <div class="pf-form-grid">
        <label>操作
          <select v-model="form.action">
            <option value="add">加仓</option>
            <option value="hold">持有</option>
            <option value="reduce">减仓</option>
            <option value="stop_loss">止损</option>
          </select>
        </label>
        <label>置信度
          <input v-model.number="form.confidence" type="number" min="0" max="100" />
        </label>
        <label class="wide">目标仓位
          <input v-model="form.target_weight" placeholder="如 20%" />
        </label>
        <label class="wide">理由
          <textarea v-model="form.reason" rows="2" />
        </label>
        <label class="wide">风险
          <textarea v-model="form.risk" rows="2" />
        </label>
        <fieldset v-for="group in groups" :key="group.key" class="wide pf-block">
          <legend>{{ group.label }}条件</legend>
          <div v-for="(row, index) in form[group.key]" :key="index" class="pf-block">
            <label>提醒方式
              <select v-model="row.kind">
                <option value="manual_check">需人工核查</option>
                <option value="price_threshold">可自动提醒</option>
              </select>
            </label>
            <label v-if="group.key === 'add_plan'">加仓类型 <input v-model="row.type" /></label>
            <template v-if="row.kind === 'price_threshold'">
              <label>方向
                <select v-model="row.direction">
                  <option disabled :value="undefined">请选择方向</option>
                  <option value="at_or_above">达到或高于</option>
                  <option value="at_or_below">达到或低于</option>
                </select>
              </label>
              <label>价格（元） <input v-model="row.price" inputmode="decimal" /></label>
            </template>
            <label v-else>人工核查条件 <textarea v-model="row.condition" rows="2" /></label>
            <label>计划操作 <input v-model="row.action" /></label>
            <button type="button" class="pf-btn ghost" @click="form[group.key].splice(index, 1)">删除条件</button>
          </div>
          <button type="button" class="pf-btn secondary" @click="addCondition(group.key)">添加{{ group.label }}条件</button>
        </fieldset>
      </div>
      <p v-if="formError" class="pf-error">{{ formError }}</p>
      <div class="pf-actions">
        <button class="pf-btn ghost" :disabled="busy" @click="editing = false">取消修改</button>
        <button class="pf-btn primary" :disabled="busy" @click="submit">{{ busy ? '提交中...' : '保存并确认' }}</button>
      </div>
    </template>

    <p v-if="error" class="pf-error">{{ error }}</p>
  </section>
</template>

<style scoped>
.plan-flow-card { display: flex; flex-direction: column; gap: 10px; padding: 14px; border: 1px solid var(--color-primary); border-radius: var(--radius-lg); background: var(--color-surface); }
.pf-head { display: flex; justify-content: space-between; gap: 12px; align-items: flex-start; }
.pf-head div { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pf-badge { padding: 2px 7px; border-radius: 999px; background: #e8f0fe; color: var(--color-primary); font-size: var(--text-xs); }
.pf-code { color: var(--color-text-muted); font-family: var(--font-mono); font-size: var(--text-xs); }
.pf-summary { display: flex; gap: 12px; flex-wrap: wrap; font-size: var(--text-sm); }
.pf-action { color: var(--color-primary); font-weight: 600; }
p { margin: 0; line-height: 1.6; font-size: var(--text-sm); }
.pf-block { display: flex; flex-direction: column; gap: 4px; padding: 8px; border-radius: var(--radius-md); background: var(--color-surface-alt); font-size: var(--text-sm); }
.pf-block summary { cursor: pointer; }
.pf-disclosures { margin: 4px 0 0; padding-inline-start: 22px; overflow-wrap: anywhere; }
.pf-actions { display: flex; justify-content: flex-end; gap: 8px; flex-wrap: wrap; }
.pf-btn { padding: 6px 12px; border-radius: var(--radius-md); cursor: pointer; font-family: inherit; }
.pf-btn:disabled { opacity: .5; cursor: not-allowed; }
.pf-btn.primary { border: 1px solid var(--color-primary); background: var(--color-primary); color: #fff; }
.pf-btn.secondary { border: 1px solid var(--color-primary); background: var(--color-surface); color: var(--color-primary); }
.pf-btn.ghost { border: 1px solid var(--color-border); background: transparent; color: var(--color-text-muted); }
.pf-form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.pf-form-grid label { display: flex; flex-direction: column; gap: 4px; font-size: var(--text-xs); color: var(--color-text-secondary); }
.pf-form-grid .wide { grid-column: 1 / -1; }
input, select, textarea { width: 100%; box-sizing: border-box; padding: 6px 8px; border: 1px solid var(--color-border); border-radius: var(--radius-sm); background: var(--color-surface); color: var(--color-text); font: inherit; }
textarea { resize: vertical; font-family: var(--font-mono); }
.pf-error { color: var(--color-danger); font-size: var(--text-sm); }
@media (max-width: 560px) { .pf-form-grid { grid-template-columns: 1fr; } .pf-form-grid .wide { grid-column: auto; } }
</style>
