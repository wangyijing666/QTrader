<script setup lang="ts">
/**
 * 模型与成本设置卡片
 *
 * - 模型本体：provider / base_url / model_name / API Key；
 * - 价格表：每个模型可选「峰谷价」或「统一价」，峰谷时段与星期可编辑；
 * - 保存写入 settings.yaml（会重写注释），价格刷新看板生效，模型本体需重启。
 */
import { onMounted, reactive, ref } from 'vue'
import Card from '@/components/common/Card.vue'
import {
  getModelPricing,
  listAvailableModels,
  listModelPrices,
  updateModelPricing,
} from '@/api/settings'
import type { PricingBlock, PricingModel } from '@/api/settings'

type Mode = 'peak' | 'uniform'

interface PriceForm {
  hit: string | number
  miss: string | number
  output: string | number
}

interface EditableModel {
  name: string
  mode: Mode
  timezone: string
  peakDays: number[]
  periods: Array<{ start: string; end: string }>
  peak: PriceForm
  offPeak: PriceForm
  uniform: PriceForm
}

const WEEKDAYS = [
  { value: 0, label: '周一' },
  { value: 1, label: '周二' },
  { value: 2, label: '周三' },
  { value: 3, label: '周四' },
  { value: 4, label: '周五' },
  { value: 5, label: '周六' },
  { value: 6, label: '周日' },
]

const PRICE_FIELDS: Array<{ key: keyof PriceForm; label: string }> = [
  { key: 'hit', label: '缓存命中' },
  { key: 'miss', label: '缓存未命中' },
  { key: 'output', label: '输出' },
]

const DEFAULT_PERIODS = [
  { start: '09:00', end: '12:00' },
  { start: '14:00', end: '18:00' },
]

const loading = ref(true)
const saving = ref(false)
const message = ref('')
const error = ref('')
const apiKeySet = ref(false)
const apiKeyInput = ref('')

const modelForm = reactive({
  provider: '',
  base_url: '',
  model_name: '',
})

const models = ref<EditableModel[]>([])

// ── spec 102：模型列表 / 价格自动获取（取不到即回退手填）──
const fetchingModels = ref(false)
const modelsMsg = ref('')
const modelsError = ref('')
/** 上游返回的模型名（空数组表示「还没取」或「没取到」） */
const availableModels = ref<string[]>([])
/** registry 换算后的 CNY 统一价，键为模型名 */
const fetchedPrices = ref<Record<string, PricingBlock>>({})
const fetchingPrices = ref(false)
const pricesMsg = ref('')
const pricesError = ref('')

function emptyPriceForm(): PriceForm {
  return { hit: '', miss: '', output: '' }
}

function priceForm(block: PricingBlock | undefined): PriceForm {
  if (!block) return emptyPriceForm()
  const per1m = (value: number | undefined, legacy: number | undefined) => {
    if (value !== undefined && value !== null) return String(value)
    if (legacy !== undefined && legacy !== null) return String(legacy * 1000)
    return ''
  }
  return {
    hit: per1m(block.input_cache_hit_per_1m, undefined),
    miss: per1m(block.input_cache_miss_per_1m, block.input_per_1k),
    output: per1m(block.output_per_1m, block.output_per_1k),
  }
}

function toEditable(name: string, entry: PricingModel): EditableModel {
  const isPeak = Boolean(entry.peak || entry.off_peak)
  return {
    name,
    mode: isPeak ? 'peak' : 'uniform',
    timezone: entry.timezone || 'Asia/Shanghai',
    peakDays: Array.isArray(entry.peak_days) && entry.peak_days.length
      ? [...entry.peak_days]
      : [0, 1, 2, 3, 4],
    periods: Array.isArray(entry.peak_periods) && entry.peak_periods.length
      ? entry.peak_periods.map((period) => ({ ...period }))
      : DEFAULT_PERIODS.map((period) => ({ ...period })),
    peak: priceForm(entry.peak),
    offPeak: priceForm(entry.off_peak),
    uniform: isPeak ? emptyPriceForm() : priceForm(entry),
  }
}

function addModel() {
  const index = models.value.length + 1
  models.value.push({
    name: `model-${index}`,
    mode: 'uniform',
    timezone: 'Asia/Shanghai',
    peakDays: [0, 1, 2, 3, 4],
    periods: DEFAULT_PERIODS.map((period) => ({ ...period })),
    peak: emptyPriceForm(),
    offPeak: emptyPriceForm(),
    uniform: emptyPriceForm(),
  })
}

function removeModel(index: number) {
  models.value.splice(index, 1)
}

/**
 * 一键获取上游可用模型名。
 *
 * 失败是**预期内**的结果（网关不可达 / Key 失效），所以只展示原因、
 * 不动已有输入——手填永远是可用的兜底路径。
 */
async function fetchModels() {
  fetchingModels.value = true
  modelsMsg.value = ''
  modelsError.value = ''
  try {
    const response = await listAvailableModels()
    const data = response.data
    if (response.code !== 200 || !data?.ok) {
      modelsError.value = data?.reason || response.msg || '获取模型列表失败'
      availableModels.value = []
      return
    }
    availableModels.value = data.models
    modelsMsg.value = data.models.length
      ? `已获取 ${data.models.length} 个模型`
      : '上游没有返回可用模型'
  } catch (e: any) {
    modelsError.value = '获取模型列表失败: ' + (e?.message || '')
    availableModels.value = []
  } finally {
    fetchingModels.value = false
  }
}

/**
 * 一键获取价格并填入统一价。
 *
 * 只覆盖**取到价**的模型；取不到的原样保留手填值（spec 102 的核心语义：
 * 拿不到就不动，绝不写 0 冒充免费）。
 */
async function fetchPrices() {
  fetchingPrices.value = true
  pricesMsg.value = ''
  pricesError.value = ''
  try {
    const response = await listModelPrices()
    const data = response.data
    if (response.code !== 200 || !data?.ok) {
      pricesError.value = data?.reason || response.msg || '获取价格失败'
      return
    }
    fetchedPrices.value = data.models || {}
    let filled = 0
    for (const model of models.value) {
      const price = fetchedPrices.value[model.name.trim()]
      if (!price) continue
      // 取到价的一律按「统一价」写：registry 只有一档价，没有峰谷之分
      model.mode = 'uniform'
      model.uniform = priceForm(price)
      filled += 1
    }
    pricesMsg.value = filled
      ? `已填入 ${filled} 个模型的价格（USD→CNY，汇率 ${data.rate}）`
      : '已获取价格，但当前表格里的模型都没有对应价格'
  } catch (e: any) {
    pricesError.value = '获取价格失败: ' + (e?.message || '')
  } finally {
    fetchingPrices.value = false
  }
}

/** 主模型名下拉选中：填回输入框，手填仍可继续改 */
function onPickModel(event: Event) {
  const value = (event.target as HTMLSelectElement).value
  if (value) modelForm.model_name = value
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const response = await getModelPricing()
    if (response.code !== 200 || !response.data) {
      error.value = response.msg || '加载失败'
      return
    }
    const data = response.data
    modelForm.provider = data.model.provider
    modelForm.base_url = data.model.base_url
    modelForm.model_name = data.model.model_name
    apiKeySet.value = data.model.api_key_set
    apiKeyInput.value = ''
    models.value = Object.entries(data.pricing || {})
      .map(([name, entry]) => toEditable(name, entry))
  } catch (e: any) {
    error.value = '加载失败: ' + (e?.message || '')
  } finally {
    loading.value = false
  }
}

function parsePrice(raw: string | number, label: string): number | undefined {
  const value = String(raw).trim()
  if (value === '') return undefined
  const number = Number(value)
  if (!Number.isFinite(number) || number < 0) {
    throw new Error(`${label} 必须是非负数字`)
  }
  return number
}

function buildBlock(form: PriceForm, modelName: string, scope: string): PricingBlock {
  const block: PricingBlock = {}
  const mappings: Array<[keyof PriceForm, keyof PricingBlock]> = [
    ['hit', 'input_cache_hit_per_1m'],
    ['miss', 'input_cache_miss_per_1m'],
    ['output', 'output_per_1m'],
  ]
  for (const [formKey, blockKey] of mappings) {
    const value = parsePrice(form[formKey], `${modelName}.${scope}.${formKey}`)
    if (value !== undefined) block[blockKey] = value
  }
  return block
}

function validClock(value: string): boolean {
  const match = /^(\d{1,2}):(\d{2})$/.exec(value)
  if (!match) return false
  const hour = Number(match[1])
  const minute = Number(match[2])
  return hour >= 0 && hour <= 23 && minute >= 0 && minute <= 59
}

function buildPricing(): Record<string, PricingModel> {
  const result: Record<string, PricingModel> = {}
  const names = new Set<string>()
  for (const model of models.value) {
    const name = model.name.trim()
    if (!name) throw new Error('模型名不能为空')
    if (names.has(name)) throw new Error(`模型名重复：${name}`)
    names.add(name)

    if (model.mode === 'uniform') {
      result[name] = { ...buildBlock(model.uniform, name, '统一价') }
      continue
    }

    if (model.periods.length === 0) {
      throw new Error(`${name}: 峰谷价至少需要一个高峰时段`)
    }
    const periods = model.periods.map((period) => {
      const start = period.start.trim()
      const end = period.end.trim()
      if (!validClock(start) || !validClock(end)) {
        throw new Error(`${name}: 时段必须是 HH:MM`)
      }
      if (start === end) throw new Error(`${name}: 时段起止不能相同`)
      return { start, end }
    })
    if (model.peakDays.length === 0) {
      throw new Error(`${name}: 至少选择一个高峰日`)
    }
    result[name] = {
      timezone: model.timezone || 'Asia/Shanghai',
      peak_days: [...model.peakDays].sort(),
      peak_periods: periods,
      peak: buildBlock(model.peak, name, '高峰'),
      off_peak: buildBlock(model.offPeak, name, '空闲'),
    }
  }
  return result
}

async function save() {
  saving.value = true
  message.value = ''
  error.value = ''
  try {
    if (!modelForm.model_name.trim()) throw new Error('模型名不能为空')
    if (modelForm.base_url && !/^https?:\/\//.test(modelForm.base_url)) {
      throw new Error('base_url 必须以 http:// 或 https:// 开头')
    }
    const pricing = buildPricing()
    const response = await updateModelPricing({
      model: {
        provider: modelForm.provider,
        base_url: modelForm.base_url,
        model_name: modelForm.model_name,
        ...(apiKeyInput.value ? { api_key: apiKeyInput.value } : {}),
      },
      pricing_currency: 'CNY',
      pricing,
    })
    if (response.code !== 200) {
      error.value = response.msg || '保存失败'
      return
    }
    apiKeyInput.value = ''
    message.value = response.data?.restart_required
      ? '已保存；价格刷新看板生效，模型本体需重启后端'
      : '已保存；价格刷新看板即可生效'
    await load()
  } catch (e: any) {
    error.value = e?.message || '保存失败'
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <Card title="模型与成本">
    <div class="form-wrap">
      <div v-if="loading" class="hint">加载中…</div>
      <template v-else>
        <div class="section-title">当前模型</div>
        <div class="grid-2">
          <label class="field">
            <span>Provider</span>
            <input v-model="modelForm.provider" class="input" placeholder="openai" />
          </label>
          <label class="field">
            <span>模型名</span>
            <input v-model="modelForm.model_name" class="input" placeholder="deepseek-v4.1-flash" />
          </label>
          <label v-if="availableModels.length" class="field field-wide">
            <span>从上游选择（选中即填入上面的模型名，仍可手动修改）</span>
            <select class="input model-select-current" @change="onPickModel">
              <option value="">— 请选择 —</option>
              <option v-for="name in availableModels" :key="name" class="model-option" :value="name">
                {{ name }}
              </option>
            </select>
          </label>
          <label class="field field-wide">
            <span>Base URL</span>
            <input v-model="modelForm.base_url" class="input" placeholder="https://…/v1" />
          </label>
          <label class="field field-wide">
            <span>API Key</span>
            <input
              v-model="apiKeyInput"
              class="input"
              type="password"
              :placeholder="apiKeySet ? '已配置；留空表示不修改' : '未配置'"
            />
          </label>
        </div>
        <div class="hint">模型本体修改后需重启后端；API Key 留空或回传脱敏值均不会修改。</div>

        <div class="fetch-row">
          <button
            type="button"
            class="btn-ghost btn-fetch-models"
            :disabled="fetchingModels"
            @click="fetchModels"
          >
            {{ fetchingModels ? '获取中…' : '获取模型列表' }}
          </button>
          <span class="hint">用已保存的 Base URL 与 API Key 向上游查询；取不到时可继续手动输入。</span>
        </div>
        <div v-if="modelsMsg" class="msg">{{ modelsMsg }}</div>
        <div v-if="modelsError" class="msg err">{{ modelsError }}</div>
        <div v-if="!fetchingModels && !modelsError && availableModels.length === 0 && modelsMsg" class="msg">
          没有返回可用模型
        </div>

        <div class="section-title">
          价格表
          <span class="currency">CNY（元 / 百万 tokens）</span>
        </div>

        <div class="fetch-row">
          <button
            type="button"
            class="btn-ghost btn-fetch-prices"
            :disabled="fetchingPrices"
            @click="fetchPrices"
          >
            {{ fetchingPrices ? '获取中…' : '自动获取价格' }}
          </button>
          <span class="hint">
            来自 models.dev，按汇率换算成人民币后填入统一价；取不到的模型保持手填值不动。
          </span>
        </div>
        <div v-if="pricesMsg" class="msg">{{ pricesMsg }}</div>
        <div v-if="pricesError" class="msg err">{{ pricesError }}</div>

        <div v-for="(model, index) in models" :key="index" class="model-block">
          <div class="model-head">
            <input v-model="model.name" class="input model-name" placeholder="模型名" />
            <select v-model="model.mode" class="input mode-select">
              <option value="peak">峰谷价</option>
              <option value="uniform">统一价</option>
            </select>
            <button type="button" class="btn-ghost" @click="removeModel(index)">删除</button>
          </div>

          <template v-if="model.mode === 'peak'">
            <div class="sub-title">高峰时段</div>
            <div v-for="(period, periodIndex) in model.periods" :key="periodIndex" class="period-row">
              <input v-model="period.start" class="input time-input" placeholder="09:00" />
              <span>—</span>
              <input v-model="period.end" class="input time-input" placeholder="12:00" />
              <button type="button" class="btn-ghost" @click="model.periods.splice(periodIndex, 1)">
                删除
              </button>
            </div>
            <button type="button" class="btn-ghost" @click="model.periods.push({ start: '', end: '' })">
              + 添加时段
            </button>

            <div class="weekdays">
              <span>高峰日：</span>
              <label v-for="day in WEEKDAYS" :key="day.value" class="weekday">
                <input v-model="model.peakDays" type="checkbox" :value="day.value" />
                {{ day.label }}
              </label>
            </div>

            <div class="price-grid">
              <label v-for="field in PRICE_FIELDS" :key="`peak-${field.key}`" class="field">
                <span>高峰 · {{ field.label }}</span>
                <input v-model="model.peak[field.key]" class="input" type="number" min="0" step="0.0001" />
              </label>
            </div>

            <div class="sub-title">空闲时段（其余时间，含周末与法定节假日）</div>
            <div class="price-grid">
              <label v-for="field in PRICE_FIELDS" :key="`off-${field.key}`" class="field">
                <span>空闲 · {{ field.label }}</span>
                <input v-model="model.offPeak[field.key]" class="input" type="number" min="0" step="0.0001" />
              </label>
            </div>
          </template>

          <template v-else>
            <div class="price-grid">
              <label v-for="field in PRICE_FIELDS" :key="`uniform-${field.key}`" class="field">
                <span>{{ field.label }}</span>
                <input v-model="model.uniform[field.key]" class="input" type="number" min="0" step="0.0001" />
              </label>
            </div>
          </template>
        </div>

        <button type="button" class="btn-ghost" @click="addModel">+ 添加模型</button>

        <div class="actions">
          <button type="button" class="btn-primary" :disabled="saving" @click="save">
            {{ saving ? '保存中...' : '保存' }}
          </button>
          <span v-if="message" class="msg">{{ message }}</span>
          <span v-if="error" class="msg err">{{ error }}</span>
        </div>

        <div class="hint">
          价格保存后刷新指标看板即可生效；模型本体修改需重启后端。
          保存会重写 settings.yaml，原有注释会丢失。
        </div>
      </template>
    </div>
  </Card>
</template>

<style scoped>
.form-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.section-title {
  margin-top: var(--space-2);
  font-size: var(--text-lg);
  font-weight: 600;
}

.currency {
  margin-left: var(--space-2);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  font-weight: 400;
}

.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: var(--space-3);
}

.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.field-wide {
  grid-column: 1 / -1;
}

.field span {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.input {
  padding: 6px 8px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface);
  color: inherit;
  font-family: inherit;
  font-size: var(--text-base);
}

.model-block {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-md);
  background: var(--color-surface-hover);
}

.model-head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.model-name {
  flex: 1;
  min-width: 0;
}

.mode-select {
  width: 110px;
}

.period-row {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.time-input {
  width: 80px;
}

.weekdays {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.weekday {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.price-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--space-2);
}

.sub-title {
  margin-top: var(--space-1);
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  font-weight: 500;
}

.btn-primary,
.btn-ghost {
  padding: 6px 12px;
  border-radius: var(--radius-md);
  font-family: inherit;
  font-size: var(--text-base);
  cursor: pointer;
}

.btn-primary {
  border: 1px solid var(--color-primary);
  background: var(--color-primary);
  color: #fff;
}

.btn-primary:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.btn-ghost {
  border: 1px solid var(--color-border);
  background: var(--color-surface);
  color: var(--color-text-secondary);
}

.actions {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.fetch-row {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.msg {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
}

.msg.err {
  color: var(--color-danger);
}

.hint {
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  line-height: 1.5;
}
</style>
