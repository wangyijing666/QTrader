<template>
  <!-- 遮罩 + 右侧抽屉（fixed 挂 body 流，避免父级 overflow 裁切） -->
  <div v-if="open" class="bt-drawer-mask" @click="close()"></div>
  <aside v-if="open" class="bt-drawer" role="dialog" aria-label="回测参数">
    <div class="bt-drawer-head">
      <b>回测参数</b>
      <span class="bt-drawer-sub">{{ strategy?.name || '未选择策略' }}</span>
      <span class="bt-drawer-close" title="关闭 (Esc)" @click="close()">×</span>
    </div>

    <!-- 回测口径（全策略共用） -->
    <div class="bt-drawer-grp">回测口径（全策略共用）</div>
    <div class="bt-params-field">
      <label>{{ level === '1m' ? '回测天数' : '总天数' }}</label>
      <input v-model.number="localDays" type="number" class="input"
        :min="level === '1m' ? 1 : 30" :step="level === '1m' ? 1 : 10" />
    </div>
    <div class="bt-params-field">
      <label>交易成本</label>
      <select v-model="localCommission" class="select">
        <option value="0.0001">万1（最低5元）</option>
        <option value="0.0002">万2（最低5元）</option>
        <option value="0.0003">万3（最低5元）</option>
        <option value="0.0005">万5（最低5元）</option>
      </select>
    </div>
    <div v-if="strategy?.key === 'nine-turn'" class="bt-params-field">
      <label>九转版本</label>
      <select :value="btMode" class="select" @change="emit('update:mode', ($event.target as HTMLSelectElement).value as 'simplified' | 'full')">
        <option value="simplified">简化版（Setup 9，同花顺口径）</option>
        <option value="full">完整版（9 + 13 Countdown）</option>
      </select>
    </div>

    <!-- 策略参数（schema 动态渲染，默认值取自策略 default_params） -->
    <template v-if="schemas.length">
      <div class="bt-drawer-grp">策略参数（随策略变化）</div>
      <div v-for="p in schemas" :key="p.key" class="bt-params-field">
        <label>{{ p.label }}</label>
        <select v-if="p.type === 'select'" v-model="localParams[p.key]" class="select">
          <option v-for="opt in p.options" :key="String(opt.value)" :value="opt.value">{{ opt.label }}</option>
        </select>
        <select v-else-if="p.type === 'bool'" v-model="localParams[p.key]" class="select">
          <option :value="true">是</option>
          <option :value="false">否</option>
        </select>
        <input v-else v-model.number="localParams[p.key]" type="number" class="input" :min="p.min" :max="p.max" :step="p.step" />
      </div>
    </template>

    <!-- 通用止盈止损族（71-SPEC：全策略可选叠加，0=关闭，ATR 周期共用） -->
    <template v-if="baseSchemas?.length">
      <div class="bt-drawer-grp">通用出场（全策略可选，0=关闭）</div>
      <div v-for="p in (baseSchemas ?? [])" :key="p.key" class="bt-params-field">
        <label>{{ p.label }}</label>
        <input v-model.number="localParams[p.key]" type="number" class="input" :min="p.min" :max="p.max" :step="p.step" />
      </div>
    </template>

    <!-- 仓位模式（75-SPEC：fixed 比例/atr 海龟/kelly 凯利/pt 价格位置） -->
    <template v-if="sizingSchemas?.length">
      <div class="bt-drawer-grp">仓位模式（全策略可选）</div>
      <div v-for="p in (sizingSchemas ?? [])" :key="p.key" class="bt-params-field">
        <label>{{ p.label }}</label>
        <select v-if="p.type === 'select'" v-model="localParams[p.key]" class="select">
          <option v-for="opt in p.options" :key="String(opt.value)" :value="opt.value">{{ opt.label }}</option>
        </select>
        <input v-else v-model.number="localParams[p.key]" type="number" class="input" :min="p.min" :max="p.max" :step="p.step" />
      </div>
    </template>

    <!-- 高级（初始金额：仅影响整手取整与资金约束） -->
    <div class="bt-drawer-grp">高级</div>
    <div class="bt-params-field">
      <label>初始金额</label>
      <input v-model.number="localCash" type="number" class="input" min="10000" step="10000" />
    </div>
    <div class="hint-text">金额仅影响整手取整与资金不足拒单，收益率与金额基本无关；过小（如10万）可能导致海龟加仓买不满</div>

    <div class="bt-drawer-btns">
      <button class="bt-btn-ghost" @click="resetDefaults">恢复默认</button>
      <button class="bt-btn-primary" @click="apply">应用并回测</button>
    </div>
  </aside>
</template>

<script setup lang="ts">
defineOptions({ name: 'BacktestParamsDrawer' })

/**
 * 回测参数抽屉（BacktestPanel 低频参数收纳，布局改版方案 A）：
 * - 打开时从父级快照一份本地副本编辑，「应用」才整体上抛 —— 不改父级状态即可放弃；
 * - 「恢复默认」回到 props.defaults（策略 default_params + 口径默认值）。
 */
import { ref, watch, onMounted, onUnmounted } from 'vue'
import type { BtParamSchema, BtParamValues } from './constants'

const props = defineProps<{
  open: boolean
  strategy: { key?: string; name?: string; default_params?: Record<string, any> } | null
  schemas: BtParamSchema[]
  /** 通用出场族 schema（71-SPEC：全策略可选叠加，独立分组渲染） */
  baseSchemas?: BtParamSchema[]
  /** 仓位模式 schema（75-SPEC：fixed/atr/kelly/pt，独立分组渲染） */
  sizingSchemas?: BtParamSchema[]
  level: string
  btMode: 'simplified' | 'full'
  days: number
  commission: string
  cash: number
  params: Record<string, any>
  /** 恢复默认用：策略 default_params 派生 + 口径默认值 */
  defaults: BtParamValues
}>()

const emit = defineEmits<{
  (e: 'update:open', v: boolean): void
  (e: 'apply', v: BtParamValues): void
  (e: 'update:mode', m: 'simplified' | 'full'): void
}>()

const localDays = ref(props.days)
const localCommission = ref(props.commission)
const localCash = ref(props.cash)
const localParams = ref<Record<string, any>>({ ...props.params })

function syncFromProps() {
  localDays.value = props.days
  localCommission.value = props.commission
  localCash.value = props.cash
  localParams.value = { ...props.params }
}
watch(() => props.open, (o) => { if (o) syncFromProps() }, { immediate: true })

function close() { emit('update:open', false) }

function apply() {
  emit('apply', {
    days: localDays.value, commission: localCommission.value,
    cash: localCash.value, params: { ...localParams.value },
  })
  close()
}

function resetDefaults() {
  localDays.value = props.defaults.days
  localCommission.value = props.defaults.commission
  localCash.value = props.defaults.cash
  localParams.value = { ...props.defaults.params }
}

function onKeydown(e: KeyboardEvent) { if (e.key === 'Escape' && props.open) close() }
onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<style scoped>
.bt-drawer-mask { position: fixed; inset: 0; background: rgba(15, 30, 55, 0.28); z-index: 1001; }
.bt-drawer { position: fixed; top: 0; right: 0; bottom: 0; width: 340px; max-width: 90vw; background: #fff; z-index: 1002; box-shadow: -6px 0 30px rgba(20, 40, 80, 0.2); padding: 16px 18px; overflow-y: auto; }
.bt-drawer-head { display: flex; align-items: baseline; gap: 8px; padding-bottom: 10px; border-bottom: 1px solid #eee; margin-bottom: 14px; }
.bt-drawer-head b { font-size: 15px; }
.bt-drawer-sub { flex: 1; color: #999; font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bt-drawer-close { font-size: 20px; color: #999; cursor: pointer; line-height: 1; padding: 0 2px; }
.bt-drawer-close:hover { color: #333; }
.bt-drawer-grp { font-size: 12.5px; font-weight: 700; color: #1a73e8; margin: 14px 0 8px; }
.bt-drawer-grp:first-of-type { margin-top: 0; }
.bt-drawer-btns { display: flex; gap: 10px; margin-top: 18px; }
.bt-drawer-btns button { flex: 1; }
.bt-btn-ghost { padding: 8px 16px; border: 1px solid #d7dee8; border-radius: 6px; background: #fff; color: #444; font-size: 13px; cursor: pointer; }
.bt-btn-primary { padding: 8px 16px; border: none; border-radius: 6px; background: #1a73e8; color: #fff; font-size: 13px; cursor: pointer; }
.bt-params-field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 11px; }
.bt-params-field label { font-size: 12px; color: #666; font-weight: 500; }
.bt-params-field .input, .bt-params-field .select { width: 100%; box-sizing: border-box; padding: 7px 10px; }
.hint-text { color: #bbb; font-size: 11px; line-height: 1.6; }
</style>
