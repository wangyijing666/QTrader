<template>
  <div class="scan-panel">
    <!-- 不支持的策略 -->
    <div v-if="supportedLoaded && !isSupported" class="scan-unsupported">
      <p>当前策略暂未支持选股。</p>
      <p class="hint">
        选股需要策略提供纯函数扫描入口（与回测共用同一套判定），
        目前已支持：{{ supported.length ? supported.join('、') : '（暂无）' }}
      </p>
    </div>

    <template v-else>
      <div class="scan-bar">
        <label class="scan-field">
          回看天数
          <input v-model.number="lookbackDays" type="number" min="1" max="30" class="scan-input" />
        </label>
        <button class="scan-btn" :disabled="loading" @click="onScan">
          {{ loading ? '扫描中…' : '开始选股' }}
        </button>
        <span v-if="loading" class="scan-tip">正在扫描全市场日K，预计 15~20 秒</span>
      </div>

      <div v-if="error" class="scan-error">{{ error }}</div>

      <template v-if="result">
        <div class="scan-summary">
          扫描 <b>{{ result.scanned }}</b> 只 · 命中 <b>{{ result.hit_count }}</b> 只 · 耗时
          <b>{{ (result.elapsed_ms / 1000).toFixed(1) }}s</b>
        </div>

        <table v-if="result.hits.length" class="scan-table">
          <thead>
            <tr>
              <th>代码</th><th>名称</th><th>信号日</th><th class="num">价格</th>
              <th>信号理由</th><th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="h in result.hits" :key="h.code + h.date">
              <td class="mono">{{ h.code }}</td>
              <td>{{ h.name || '-' }}</td>
              <td class="mono">{{ fmtDate(h.date) }}</td>
              <td class="num mono">{{ h.price.toFixed(2) }}</td>
              <td class="reason">{{ h.reason }}</td>
              <td><RouterLink :to="`/stock/${h.code}`" class="scan-link">详情</RouterLink></td>
            </tr>
          </tbody>
        </table>
        <div v-else class="scan-empty">近 {{ lookbackDays }} 日无买入信号</div>
      </template>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { getScannableStrategies, scanStrategy, type ScanResult } from '@/api/strategies'

const props = defineProps<{ strategyKey: string }>()

const supported = ref<string[]>([])
const supportedLoaded = ref(false)
const lookbackDays = ref(5)
const loading = ref(false)
const error = ref('')
const result = ref<ScanResult | null>(null)

const isSupported = computed(() => supported.value.includes(props.strategyKey))

async function loadSupported(): Promise<void> {
  try {
    const r = await getScannableStrategies()
    supported.value = r.code === 200 ? r.data : []
  } catch {
    supported.value = []
  } finally {
    supportedLoaded.value = true
  }
}

async function onScan(): Promise<void> {
  loading.value = true
  error.value = ''
  result.value = null
  try {
    const r = await scanStrategy({
      strategy_key: props.strategyKey,
      lookback_days: lookbackDays.value,
    })
    result.value = r.data
  } catch (e: unknown) {
    error.value = e instanceof Error ? e.message : '选股失败'
  } finally {
    loading.value = false
  }
}

function fmtDate(d: string): string {
  return d.length === 8 ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}` : d
}

watch(() => props.strategyKey, () => {
  result.value = null
  error.value = ''
})

onMounted(loadSupported)
</script>

<style scoped>
.scan-panel { min-height: 200px; }
.scan-unsupported { padding: 24px; color: #666; font-size: 13px; }
.scan-unsupported .hint { margin-top: 8px; color: #999; font-size: 12px; }
.scan-bar { display: flex; align-items: center; gap: 16px; margin-bottom: 16px; }
.scan-field { display: flex; align-items: center; gap: 8px; font-size: 13px; color: #333; }
.scan-input { width: 72px; padding: 6px 8px; border: 1px solid #d0d0d0; border-radius: 4px; font-size: 13px; }
.scan-btn { padding: 7px 20px; background: #1a73e8; color: #fff; border: none; border-radius: 4px; font-size: 13px; cursor: pointer; }
.scan-btn:disabled { background: #a8c4ec; cursor: not-allowed; }
.scan-tip { color: #999; font-size: 12px; }
.scan-error { padding: 10px 12px; background: #fdecec; color: #c5221f; border-radius: 4px; font-size: 13px; margin-bottom: 12px; }
.scan-summary { margin-bottom: 10px; font-size: 13px; color: #333; }
.scan-summary b { color: #1a73e8; }
.scan-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.scan-table th { text-align: left; padding: 8px 10px; background: #f5f7fa; color: #555; font-weight: 600; border-bottom: 1px solid #e0e0e0; }
.scan-table td { padding: 8px 10px; border-bottom: 1px solid #f0f0f0; color: #333; }
.scan-table tr:hover td { background: #fafbfc; }
.scan-table .num { text-align: right; }
.mono { font-family: Consolas, Monaco, monospace; }
.reason { color: #666; }
.scan-link { color: #1a73e8; text-decoration: none; }
.scan-link:hover { text-decoration: underline; }
.scan-empty { padding: 24px; text-align: center; color: #999; font-size: 13px; }
</style>
