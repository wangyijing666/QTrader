<script setup lang="ts">
defineOptions({ name: 'SettingsPage' })
/**
 * 设置页 — 数据源配置 + 可观测性状态
 */
import { ref, onActivated, onMounted, computed, watch } from 'vue'
import { useHoldingsStore } from '@/stores/holdings'
import { getDataSourceSettings, updateDataSource } from '@/api/settings'
import { getAccountHealth, connectAccount } from '@/api/account'
import { getObservabilityStatus, updateObservability } from '@/api/observability'
import type { ObservabilityStatus } from '@/api/observability'
import { useOperationStore } from '@/stores/operation'
import Card from '@/components/common/Card.vue'
import SystemHealthCard from '@/components/settings/SystemHealthCard.vue'
import ModelPricingCard from '@/components/settings/ModelPricingCard.vue'
import McpServicesCard from '@/components/settings/McpServicesCard.vue'
import RotationConceptPool from '@/components/settings/RotationConceptPool.vue'
import type { HealthStatus, DataSourceConfig } from '@/types'

const opStore = useOperationStore()

// ── 数据源（当前仅 QMT 共享内存） ──
const holdings = useHoldingsStore()
const ds = ref<DataSourceConfig | null>(null)
let savedSource: DataSourceConfig['qmt_shared'] | null = null
const qmtEnabled = computed(() => ds.value?.qmt_shared.enabled === true)
const dsLoading = ref(true)
const dsSaving = ref(false)
const dsMsg = ref('')
const dsError = ref('')
const applyError = ref('')
const toggleMsg = ref('')
const qmtToggleBusy = ref(false)
const connecting = ref(false)
const busy = computed(() => dsLoading.value || dsSaving.value || qmtToggleBusy.value || connecting.value)
const connStatus = ref<HealthStatus | null>(null)
const connectMsg = ref('')
const healthError = ref('')
let sourceRequest = 0
let healthRequest = 0
let localChange = false
let pendingInvalidation = false
let firstActivation = true

function failure(e: any, message: string): string {
  return e?.response?.data?.msg || e?.response?.data?.error || e?.message || message
}

async function readHealth(): Promise<void> {
  const request = ++healthRequest
  healthError.value = ''
  connStatus.value = null
  try {
    const r = await getAccountHealth()
    if (request !== healthRequest) return
    if (r.code !== 200 || !r.data) throw new Error(r.msg || '连接状态不可用')
    connStatus.value = r.data
  } catch (e) {
    if (request === healthRequest) healthError.value = failure(e, '连接状态不可用')
  }
}

async function readSource(preserveRevision?: string): Promise<void> {
  pendingInvalidation = false
  const draft = preserveRevision && ds.value?.revision === preserveRevision ? ds.value.qmt_shared : null
  const request = ++sourceRequest
  dsLoading.value = true
  dsError.value = ''
  ds.value = null
  savedSource = null
  void readHealth()
  try {
    const r = await getDataSourceSettings()
    if (request !== sourceRequest) return
    if (r.code !== 200 || !r.data?.qmt_shared || typeof r.data.qmt_shared.enabled !== 'boolean') {
      throw new Error(r.msg || '数据源配置不完整')
    }
    if (typeof r.data.revision !== 'string' || !r.data.revision.trim()) {
      throw new Error('无法核验数据源配置版本，请重启后端后重试')
    }
    if (r.data.reload_pending === true) {
      applyError.value ||= '当前配置尚未应用完成，可稍后核对或重新应用。'
    } else if (r.data.reload_pending === false) {
      applyError.value = ''
    }
    savedSource = r.data.qmt_shared
    const qmt = { ...savedSource }
    if (draft && r.data.revision === preserveRevision) {
      qmt.account_id = draft.account_id
      qmt.auto_inject = draft.auto_inject
      qmt.request_timeout = draft.request_timeout
    }
    ds.value = { ...r.data, qmt_shared: qmt }
  } catch (e) {
    if (request === sourceRequest) dsError.value = failure(e, '请检查后端服务')
  } finally {
    if (request === sourceRequest) dsLoading.value = false
  }
}

function invalidateAccount(): void {
  localChange = true
  try {
    holdings.resetAccount()
  } finally {
    localChange = false
  }
}

watch(() => holdings.accountVersion, () => {
  if (localChange) return
  if (dsSaving.value || qmtToggleBusy.value) {
    // 服务端的通知可能在本页回执之前送达。先完成当前写入的核验。
    pendingInvalidation = true
    return
  }
  dsMsg.value = '其他标签页已更改数据源，正在重新读取服务器配置'
  connectMsg.value = toggleMsg.value = ''
  void readSource()
}, { flush: 'sync' })

// ── 可观测性状态 ──
const obsStatus = ref<ObservabilityStatus | null>(null)
const obsError = ref('')
const obsMsg = ref('')
const obsSaving = ref(false)
const metricsUrl = `${window.location.origin}/metrics`

async function toggleObservability(field: 'tracing_enabled' | 'metrics_enabled', event: Event) {
  const input = event.target as HTMLInputElement
  const value = input.checked
  const current = field === 'tracing_enabled' ? obsStatus.value?.tracing : obsStatus.value?.metrics
  input.checked = current?.enabled === true
  if (obsSaving.value || !current) return
  obsSaving.value = true
  obsMsg.value = ''
  try {
    const r = await updateObservability({ [field]: value })
    if (r.code === 200) {
      current.enabled = value
      obsMsg.value = '已保存，重启后端后生效'
    } else {
      obsMsg.value = r.msg || '保存失败'
    }
  } catch (e: any) {
    obsMsg.value = '保存失败: ' + (e.message || '')
  } finally {
    obsSaving.value = false
  }
}

async function readObservability(): Promise<void> {
  obsError.value = ''
  try {
    const r = await getObservabilityStatus()
    if (r?.code !== 200 || !r.data) throw new Error(r?.msg || '观测状态不可用')
    obsStatus.value = r.data
  } catch (e) {
    obsError.value = failure(e, '观测状态不可用')
  }
}

onMounted(async () => {
  const opId = opStore.start('正在加载设置', 'ui')
  await Promise.all([readSource(), readObservability()])
  if (dsError.value) opStore.fail(opId, '数据源配置读取失败')
  else opStore.complete(opId, '设置加载完成')
})

onActivated(() => {
  if (firstActivation) {
    firstActivation = false
    return
  }
  if (!busy.value) void readSource(ds.value?.revision)
  if (!obsStatus.value) void readObservability()
})

async function submitSource(data: Parameters<typeof updateDataSource>[0]) {
  const request = sourceRequest
  const r = await updateDataSource(data).catch(async error => {
    const response = error?.response
    const body = response?.data
    if (body?.data?.reason_code === 'data_source_revision_conflict' || body?.data?.configuration_saved === true) {
      return body as Awaited<ReturnType<typeof updateDataSource>>
    }
    if (!response || (response.status >= 500 && body?.data?.configuration_saved !== false)) {
      invalidateAccount()
      await readSource()
      throw new Error(ds.value ? '未收到保存回执，已重新读取服务器配置，请核对后再修改' :
        '未收到保存回执，暂时无法核实服务器配置，请重新读取')
    }
    throw error
  })
  if (r.data?.reason_code === 'data_source_revision_conflict' || request !== sourceRequest) {
    invalidateAccount()
    await readSource()
    throw new Error(r.code === 409 && r.msg ? r.msg : '数据源配置已变更，请重新核对')
  }
  if (r.code === 200) {
    applyError.value = ''
    return r
  }
  if (r.data?.configuration_saved !== true) throw new Error(r.msg || r.message || '服务器未接受配置')
  applyError.value = r.msg || '配置已保存，但尚未应用到当前连接。'
  invalidateAccount()
  await readSource()
  return null
}

async function save(reapply = false): Promise<void> {
  if (busy.value || !ds.value || !savedSource) return
  const { active, revision, qmt_shared: s } = ds.value
  if (!reapply && (!Number.isFinite(s.request_timeout) || s.request_timeout <= 0)) {
    dsMsg.value = '保存失败，请填入大于零的请求超时秒数'
    return
  }
  dsSaving.value = true
  dsMsg.value = toggleMsg.value = connectMsg.value = ''
  try {
    // 脱敏账号仅供显示。没有修改的字段不随其他设置写回。
    const changes: NonNullable<Parameters<typeof updateDataSource>[0]['qmt_shared']> = {}
    if (s.auto_inject !== savedSource.auto_inject) changes.auto_inject = s.auto_inject
    if (s.account_id.trim() !== savedSource.account_id) changes.account_id = s.account_id.trim()
    if (s.request_timeout !== savedSource.request_timeout) changes.request_timeout = s.request_timeout
    const r = await submitSource(reapply ? {} : { revision, active, qmt_shared: changes })
    if (!r) return
    dsMsg.value = reapply ? '已重新应用配置' : r.data?.account_changed ? '账户配置已更新' : '配置已保存'
    if (r.data?.account_changed || !r.data?.connected) invalidateAccount()
    await readSource()
  } catch (e) {
    dsMsg.value = '保存失败，' + failure(e, '请检查后端服务')
  } finally {
    dsSaving.value = false
    if (pendingInvalidation) void readSource()
  }
}

async function toggleQmt(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const enabled = input.checked
  input.checked = qmtEnabled.value
  if (busy.value || !ds.value) return
  qmtToggleBusy.value = true
  dsMsg.value = toggleMsg.value = connectMsg.value = ''
  try {
    const r = await submitSource({ revision: ds.value.revision, qmt_shared: { enabled } })
    if (!r) return
    invalidateAccount()
    if (!r.data?.revision || !ds.value) {
      await readSource()
      toggleMsg.value = '已更新，已重新读取数据源配置'
      return
    }
    ds.value.revision = r.data.revision
    ds.value.qmt_shared.enabled = enabled
    ++healthRequest
    healthError.value = ''
    connStatus.value = {
      account_id: '', source: r.data?.active,
      connected: r.data?.connected === true && enabled, disabled: !enabled,
      last_check: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
      error: enabled ? '' : '数据源已手动停用',
    }
    toggleMsg.value = enabled ? '数据源已启用' : '数据源已手动停用，后台不再发起请求'
    if (enabled) await readHealth()
  } catch (e) {
    toggleMsg.value = '操作失败，' + failure(e, '请检查后端服务')
  } finally {
    qmtToggleBusy.value = false
    if (pendingInvalidation) void readSource(ds.value?.revision)
  }
}

async function manualConnect(): Promise<void> {
  if (busy.value || applyError.value || !qmtEnabled.value) return
  connecting.value = true
  connectMsg.value = '正在连接已保存的账户…'
  try {
    const r = await connectAccount()
    if (r.code !== 200) throw new Error(r.msg || r.message || '服务未就绪')
    await readHealth()
    connectMsg.value = connStatus.value?.connected ? '连接成功' : '未能确认连接，请检查 QMT'
  } catch (e) {
    connectMsg.value = '连接失败，' + failure(e, '请检查后端服务')
    ++healthRequest
    connStatus.value = null
  } finally {
    connecting.value = false
  }
}
</script>

<template>
  <!-- ── 系统健康（53-SPEC：MySQL/QMT/调度器/数据新鲜度/告警/LLM/日志/WS 一屏体检）── -->
  <SystemHealthCard />

  <!-- ── 数据源状态 ── -->
  <Card title="数据源">
    <div v-if="dsLoading" role="status" class="hint">正在读取数据源配置…</div>
    <div v-else-if="dsError" class="actions" role="alert">
      <span class="msg err">读取配置失败，{{ dsError }}</span>
      <button type="button" data-test="retry-source" class="btn-primary" @click="readSource()">重新读取</button>
    </div>
    <div v-else-if="ds" class="form-wrap">
      <div class="hint">
        当前数据源：QMT 共享内存（qmt_shared）。
        手动停用后，心跳、任务和业务请求都不会再访问该数据源。
      </div>

      <div class="field">
        <div v-if="applyError" class="actions" role="alert">
          <span class="msg err">{{ applyError }}</span>
          <button type="button" data-test="retry-apply" class="btn-primary" :disabled="busy" @click="save(true)">重新应用</button>
        </div>
        <label for="qmt-source">当前数据源</label>
        <select id="qmt-source" v-model="ds.active" :disabled="busy" data-test="source-select" class="input">
          <option value="qmt_shared">QMT 共享内存（qmt_shared）</option>
        </select>
      </div>

      <div class="obs-toggle-row">
        <label class="toggle">
          <input data-test="qmt-enabled-toggle" type="checkbox" :checked="qmtEnabled"
            aria-label="启用 QMT 数据源" :disabled="busy || !!applyError" @change="toggleQmt" />
          <span class="slider"></span>
        </label>
        <strong>{{ qmtEnabled ? 'QMT 已启用' : 'QMT 已手动停用' }}</strong>
      </div>

      <span v-if="toggleMsg" role="status" class="msg" :class="{ err: toggleMsg.includes('失败') }">{{ toggleMsg }}</span>
      <hr />

      <!-- ── 连接状态 ── -->
      <div class="status-section">
        <div class="status-row">
          <span>连接状态</span>
          <strong v-if="!qmtEnabled" class="off">已手动停用</strong>
          <strong v-else-if="!connStatus" class="off">{{ healthError || connectMsg ? '未核实' : '正在核实…' }}</strong>
          <strong v-else :class="connStatus.connected ? 'up' : 'down'">{{ connStatus.connected ? '已连接' : '未连接' }}</strong>
        </div>
        <div v-if="healthError" class="msg err" role="alert">{{ healthError }}</div>
        <div class="status-row">账户 {{ ds.qmt_shared.account_id_set ? '已配置' : '—' }}</div>
        <div class="status-row">最后检查 {{ connStatus?.last_check || '—' }}</div>
        <div class="actions">
          <button class="btn-primary" :disabled="!qmtEnabled || busy || !!applyError" @click="manualConnect">手动连接</button>
          <span v-if="connectMsg" role="status" class="msg">{{ connectMsg }}</span>
        </div>
        <div class="hint">
          {{ qmtEnabled ? '启用时每分钟检测一次连接状态' : '已停用：不会探测 QMT，也不会调用 QMT 接口' }}
        </div>
      </div>
    </div>
  </Card>

  <!-- ── QMT 共享内存配置 ── -->
  <Card v-if="ds" title="QMT 共享内存配置">
    <div class="form-wrap">
      <div class="hint">
        服务端需在 QMT 策略编辑器挂载并运行 qmt_collect/qmt_shared_loader.py。
        启动后本服务会自动把数据服务注入 QMT；未挂载加载器时数据源显示离线。
      </div>
      <div class="obs-toggle-row">
        <label class="toggle">
          <input data-test="shared-auto-inject-toggle" type="checkbox"
            v-model="ds.qmt_shared.auto_inject" aria-label="自动注入 QMT 服务" :disabled="busy" />
          <span class="slider"></span>
        </label>
        <strong>{{ ds.qmt_shared.auto_inject ? '自动注入已开启' : '自动注入已关闭' }}</strong>
      </div>
      <div class="hint">
        共享内存名与响应文件路径仅由 client/settings.yaml 维护，此页只读展示。
      </div>
      <div class="field">
        <label for="qmt-loader_memory">加载器共享内存</label>
        <input id="qmt-loader_memory" v-model="ds.qmt_shared.loader_memory" class="input" disabled />
      </div>
      <div class="field">
        <label for="qmt-request_memory">请求共享内存</label>
        <input id="qmt-request_memory" v-model="ds.qmt_shared.request_memory" class="input" disabled />
      </div>
      <div class="field">
        <label for="qmt-result_memory">结果共享内存</label>
        <input id="qmt-result_memory" v-model="ds.qmt_shared.result_memory" class="input" disabled />
      </div>
      <div class="field">
        <label for="qmt-data_path">控制文件路径</label>
        <input id="qmt-data_path" v-model="ds.qmt_shared.data_path" class="input" disabled />
      </div>
      <div class="field">
        <label for="qmt-timeout">请求超时（秒）</label>
        <input id="qmt-timeout" v-model.number="ds.qmt_shared.request_timeout" :disabled="busy" type="number" min="0" step="any" class="input" />
      </div>
      <div class="field">
        <label for="qmt-account">证券账户 ID</label>
        <input id="qmt-account" v-model="ds.qmt_shared.account_id" autocomplete="off" :disabled="busy"
          aria-describedby="qmt-account-help" placeholder="填入资金账号" class="input" />
        <div id="qmt-account-help" class="hint">留空或保留脱敏值不会更换账户。修改后请先保存，再手动连接。</div>
      </div>
      <div class="actions">
        <button class="btn-primary" :disabled="busy" @click="save()">
          {{ dsSaving ? '保存中...' : '保存配置' }}
        </button>
        <span v-if="dsMsg" role="status" class="msg" :class="{ err: dsMsg.includes('失败') }">{{ dsMsg }}</span>
      </div>
    </div>
  </Card>

  <!-- ── 模型与成本（spec 100：峰谷价 / 统一价 / 缓存命中拆分）── -->
  <ModelPricingCard />
  <McpServicesCard />
  <RotationConceptPool />

  <!-- ── 可观测性状态（39-AI-Agent生产级优化SPEC Phase 1）── -->
  <Card title="可观测性">
    <div class="form-wrap">
      <div v-if="obsStatus" class="obs-grid">
        <!-- 追踪 -->
        <div class="obs-item">
          <div class="obs-label">OpenTelemetry 追踪</div>
          <div class="obs-toggle-row">
            <label class="toggle">
              <input type="checkbox" aria-label="启用请求追踪" :checked="obsStatus.tracing.enabled"
                :disabled="obsSaving"
                @change="toggleObservability('tracing_enabled', $event)" />
              <span class="slider"></span>
            </label>
            <span :class="obsStatus.tracing.enabled ? 'up' : 'off'">
              {{ obsStatus.tracing.enabled ? '已启用' : '未启用' }}
            </span>
          </div>
          <div class="obs-row">
            <span>输出：</span>
            <span>{{ obsStatus.tracing.endpoint === 'console' ? '控制台' : obsStatus.tracing.endpoint }}</span>
          </div>
          <div class="obs-row">
            <span>采样率：</span>
            <span>{{ (obsStatus.tracing.sample_rate * 100).toFixed(0) }}%</span>
          </div>
        </div>
        <!-- 指标 -->
        <div class="obs-item">
          <div class="obs-label">Prometheus 指标</div>
          <div class="obs-toggle-row">
            <label class="toggle">
              <input type="checkbox" aria-label="启用指标采集" :checked="obsStatus.metrics.enabled"
                :disabled="obsSaving"
                @change="toggleObservability('metrics_enabled', $event)" />
              <span class="slider"></span>
            </label>
            <span :class="obsStatus.metrics.enabled ? 'up' : 'off'">
              {{ obsStatus.metrics.enabled ? '已启用' : '未启用' }}
            </span>
          </div>
          <div class="obs-row">
            <span>端点：</span>
            <code>{{ obsStatus.metrics.endpoint }}</code>
          </div>
          <div v-if="obsStatus.metrics.enabled" class="obs-row">
            <span>拉取：</span>
            <code>curl {{ metricsUrl }}</code>
          </div>
        </div>
      </div>
      <div v-else-if="obsError" class="obs-error">
        状态查询失败：{{ obsError }}（需重启后端服务生效）
      </div>
      <div v-else class="obs-loading">加载中...</div>
      <div v-if="obsMsg" class="obs-msg" :class="{ err: obsMsg.includes('失败') }">{{ obsMsg }}</div>
      <div class="hint">
        开关修改后需重启后端服务生效。依赖已预装（opentelemetry + prometheus-client）。
      </div>
    </div>
  </Card>
</template>

<style scoped>
.form-wrap { max-width: 580px; overflow-wrap: anywhere; display: flex; flex-direction: column; gap: 14px; }
.field label {
  display: block;
  font-size: 13px;
  color: var(--color-text-secondary);
  margin-bottom: 4px;
}
.input {
  width: 100%;
  padding: 8px 12px;
  border: 1px solid #ddd;
  border-radius: 6px;
  font-size: 13px;
  outline: none;
  font-family: monospace;
}
.input:focus { border-color: var(--color-primary); }
.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
}
.btn-primary {
  padding: 8px 18px;
  border: none;
  border-radius: 6px;
  cursor: pointer;
  font-size: 13px;
  background: var(--color-primary);
  color: #fff;
}
.btn-primary:disabled { opacity: .6; cursor: not-allowed; }
.msg { font-size: 13px; color: var(--color-text-secondary); }
.msg.err { color: var(--color-danger); }

/* 状态 */
.status-section {
  font-size: 13px;
  color: var(--color-text-secondary);
  line-height: 1.8;
}
.status-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.up { color: var(--color-down); }
.down { color: var(--color-danger); }
.off { color: var(--color-text-secondary); }
.hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--color-text-secondary);
  line-height: 1.6;
}
hr { border: none; border-top: 1px solid #f0f0f0; }

/* 可观测性 */
.obs-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 240px), 1fr));
  gap: 16px;
}
.obs-item {
  min-width: 0;
  padding: 12px;
  background: #f8f9fa;
  border-radius: 8px;
  font-size: 13px;
  color: var(--color-text-secondary);
  line-height: 1.8;
}
.obs-label {
  font-weight: 600;
  color: #333;
  margin-bottom: 6px;
  font-size: 13px;
}
.obs-row {
  display: flex;
  gap: 6px;
  align-items: center;
}
.obs-row > :first-child { flex-shrink: 0; }
.obs-row code {
  min-width: 0;
  white-space: normal;
  font-size: 12px;
  background: #e8eaed;
  padding: 1px 5px;
  border-radius: 3px;
  font-family: monospace;
}
.obs-loading {
  font-size: 13px;
  color: var(--color-text-secondary);
  padding: 12px 0;
}
.obs-error {
  font-size: 13px;
  color: var(--color-danger);
  padding: 12px;
  background: #fff5f5;
  border-radius: 8px;
  border: 1px solid #fecaca;
}
.obs-msg {
  font-size: 13px;
  color: var(--color-down);
  padding: 6px 0;
}
.obs-msg.err { color: var(--color-danger); }
.obs-toggle-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}

/* 开关按钮 */
.toggle {
  position: relative;
  display: inline-block;
  width: 36px;
  height: 20px;
  flex-shrink: 0;
}
.toggle input { opacity: 0; width: 0; height: 0; }
.toggle .slider {
  position: absolute;
  inset: 0;
  background: #ccc;
  border-radius: 20px;
  cursor: pointer;
  transition: background 0.2s;
}
.toggle .slider::before {
  content: '';
  position: absolute;
  width: 16px;
  height: 16px;
  left: 2px;
  bottom: 2px;
  background: #fff;
  border-radius: 50%;
  transition: transform 0.2s;
}
.toggle input:focus-visible + .slider { outline: 2px solid var(--color-primary); outline-offset: 3px; }
.toggle input:checked + .slider { background: #43a047; }
.toggle input:checked + .slider::before { transform: translateX(16px); }
.toggle input:disabled + .slider { opacity: 0.5; cursor: not-allowed; }
</style>
