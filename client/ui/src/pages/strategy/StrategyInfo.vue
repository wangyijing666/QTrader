<template>
  <!-- 策略说明 -->
  <div v-show="activeTab === 'meta'" class="tab-content">
    <Spinner v-if="metaLoading" />
    <div v-else class="meta-panel">
      <div class="meta-field"><label>策略名称</label><input v-model="metaForm.name" class="input" /></div>
      <div class="meta-field"><label>策略说明</label><textarea v-model="metaForm.description" class="textarea" rows="4" placeholder="描述策略逻辑、适合的市场环境、参数含义等" /></div>
      <div class="meta-field"><label>逻辑简述</label><textarea v-model="metaForm.logic_summary" class="textarea" rows="2" placeholder="一句话概述策略逻辑" /></div>
      <div class="meta-field-row">
        <div class="meta-field" style="flex:1"><label>时间框架</label><input v-model="metaForm.timeframe" class="input" disabled /></div>
        <div class="meta-field" style="flex:1"><label>策略类型</label><input v-model="metaForm.kind" class="input" disabled /></div>
      </div>
      <div v-if="metaError" class="msg-error">{{ metaError }}</div>
      <div v-if="metaSuccess" class="msg-success">{{ metaSuccess }}</div>
      <div class="meta-actions">
        <button class="btn-primary" :disabled="metaSaving" @click="saveMeta">{{ metaSaving ? '保存中...' : '保存说明' }}</button>
      </div>
    </div>
  </div>

  <!-- 策略代码 -->
  <div v-show="activeTab === 'code'" class="tab-content">
    <Spinner v-if="codeLoading" />
    <div v-else>
      <div class="editor-header">
        <span><strong>{{ strategyKey }}</strong>
          <span class="tag-builtin" style="margin-left:8px">只读</span>
        </span>
      </div>
      <textarea v-model="codeSource" class="code-editor" readonly spellcheck="false"></textarea>
    </div>
  </div>
</template>

<script setup lang="ts">
defineOptions({ name: 'StrategyInfo' })
const props = defineProps<{
  /** 当前选中策略 key */
  strategyKey: string
  /** 当前激活 tab（meta=策略说明 / code=策略代码），决定显示哪个区块；
      backtest/scan 的内容由各自面板组件负责，本组件此时不显示 */
  activeTab: 'meta' | 'backtest' | 'code' | 'scan'
}>()

import { ref, watch } from 'vue'
import { getStrategyMeta, updateStrategyMeta, getStrategyCode } from '@/api/strategies'
import Spinner from '@/components/common/Spinner.vue'

// ── 策略说明（meta）──
const metaForm = ref({ name: '', description: '', logic_summary: '', timeframe: '', kind: '' })
const metaLoading = ref(false)
const metaSaving = ref(false)
const metaError = ref('')
const metaSuccess = ref('')

watch(() => props.strategyKey, loadMeta, { immediate: true })

async function loadMeta(key: string) {
  metaLoading.value = true; metaForm.value = { name: '', description: '', logic_summary: '', timeframe: '', kind: '' }; metaError.value = ''; metaSuccess.value = ''
  try {
    const r = await getStrategyMeta(key)
    if (r.code === 200) metaForm.value = { name: r.data.name || '', description: r.data.description || '', logic_summary: r.data.logic_summary || '', timeframe: r.data.timeframe || '', kind: r.data.kind || '' }
  } catch { metaError.value = '加载说明失败' } finally { metaLoading.value = false }
}

async function saveMeta() {
  if (!props.strategyKey) return
  metaSaving.value = true; metaError.value = ''; metaSuccess.value = ''
  try { const r = await updateStrategyMeta(props.strategyKey, metaForm.value); if (r.code === 200) metaSuccess.value = '说明已保存'; else metaError.value = r.message || '保存失败' }
  catch (e: any) { metaError.value = e?.response?.data?.error || e?.response?.data?.message || e.message || '请求失败' } finally { metaSaving.value = false }
}

// ── 策略代码（code）──
const codeSource = ref('')
const codeLoading = ref(false)

// 切换策略时清空已加载代码（下次进入 code tab 重新加载）
watch(() => props.strategyKey, () => { codeSource.value = '' })

// 进入策略代码 tab 时按需加载（等价原页面 tab 按钮主动 loadCode 的兜底路径）
watch(() => props.activeTab, (tab) => {
  if (tab === 'code' && props.strategyKey && !codeSource.value) loadCode(props.strategyKey)
})

async function loadCode(key: string) {
  codeLoading.value = true; codeSource.value = ''
  try { const r = await getStrategyCode(key); if (r.code === 200) codeSource.value = r.data.source }
  catch { /* 忽略 */ } finally { codeLoading.value = false }
}
</script>

<style scoped>
.tab-content { min-height: 200px; }
.meta-panel { max-width: 600px; }
.meta-field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 12px; }
.meta-field label { font-size: 12px; color: #666; }
.meta-field-row { display: flex; gap: 12px; }
.input, .textarea, .select { padding: 6px 10px; border: 1px solid #ddd; border-radius: 6px; font-size: 13px; background: #fff; }
.textarea { resize: vertical; font-family: inherit; }
.input:disabled { background: #f5f5f5; color: #888; }
.meta-actions { display: flex; gap: 8px; margin-top: 8px; }
.btn-primary { padding: 6px 20px; border: none; border-radius: 6px; font-size: 13px; cursor: pointer; background: #1a73e8; color: #fff; }
.btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }
.tag-builtin { font-size: 10px; padding: 0 5px; border-radius: 4px; background: #e3f2fd; color: #1565c0; }
.editor-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
.code-editor { width: 100%; min-height: 420px; padding: 12px; border: 1px solid #ddd; border-radius: 6px; font-family: 'Cascadia Code', 'Fira Code', 'Consolas', monospace; font-size: 13px; line-height: 1.5; resize: vertical; background: #fafafa; tab-size: 4; }
.code-editor:focus { outline: none; border-color: #1a73e8; }
.code-editor[readonly] { background: #f5f5f5; cursor: default; }
.msg-error { color: #d32f2f; font-size: 12px; padding: 6px 0; }
.msg-success { color: #2e7d32; font-size: 12px; padding: 6px 0; }
</style>