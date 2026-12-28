<script setup lang="ts">
/**
 * 研报知识库（spec 89 §2.7）
 *
 * 检索框 → 结果卡：片段文本 + 来源徽标 + 可点 URL + 分数 + 引用展开。
 * 四态渲染：loading / 空结果 / abstain（未找到依据）/ 错误。
 *
 * 「重建索引」走 `stores/operation.ts` 的操作条（与全站其它长任务一致），
 * 并轮询 `/api/local/kb/stats` 直到 `last_run.status !== 'running'`。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { getKbStats, reindexKb, searchKb } from '@/api/kb'
import type { KbItem, KbSearchResult, KbStats } from '@/api/kb'
import { useOperationStore } from '@/stores/operation'

const query = ref('')
const stockCode = ref('')
const dateFrom = ref('')
const topK = ref(5)

const loading = ref(false)
const reindexing = ref(false)
const error = ref('')
const result = ref<KbSearchResult | null>(null)
const stats = ref<KbStats | null>(null)
const expanded = ref<number | null>(null)
const searched = ref(false)

let pollTimer: ReturnType<typeof setInterval> | null = null

const items = computed<KbItem[]>(() => result.value?.items ?? [])
const trace = computed(() => result.value?.trace ?? null)
const isAbstain = computed(() => !!result.value && result.value.ok === true
  && result.value.verdict === 'abstain' && searched.value && !error.value)
const isEmptyAnswer = computed(() => !!result.value && searched.value
  && !error.value && result.value.ok === true
  && result.value.verdict === 'answer' && items.value.length === 0)
/** 链路故障（`ok=false`）—— **与拒答是两种语义**，视觉上必须可区分（spec 90 §2.6） */
const failureText = computed(() => {
  if (error.value) return error.value
  const r = result.value
  if (r && r.ok === false) return r.error || r.note || '检索失败'
  return ''
})
const isFailure = computed(() => !!failureText.value)

/** 拒答原因文案：闭集由后端 `abstention.REASONS` 定义，前端只做展示映射 */
const REASON_LABEL: Record<string, string> = {
  empty_results: '语料里没有命中',
  below_low: '相关度过低（放宽重检后仍未达标）',
  below_floor: '相关度低于绝对下限',
  config_disabled: '拒答未启用',
}
const abstainReason = computed(() => {
  const r = result.value?.reason
  if (!r) return '未找到依据'
  return REASON_LABEL[r] ?? r
})
/** 是否尝试过放宽重检（据此提示"已经帮你放宽过了"） */
const relaxRounds = computed(() => {
  const r = result.value
  if (!r) return 0
  if (r.trace?.abstain?.relax_rounds_used) return r.trace.abstain.relax_rounds_used
  return r.relaxed ? 1 : 0
})

/** 来源徽标文案：类型 → 中文（后端 source.type 是英文枚举） */
const SOURCE_LABEL: Record<string, string> = {
  report: '研报', news: '资讯', review: '复盘', catalyst: '催化剂', knowledge: '记忆',
}
function sourceLabel(type: string | null): string {
  if (!type) return '未知来源'
  return SOURCE_LABEL[type] ?? type
}

function pct(v: number | undefined): string {
  if (v === undefined || v === null || Number.isNaN(v)) return '-'
  return v.toFixed(4)
}

async function doSearch() {
  if (!query.value.trim()) {
    error.value = '请输入检索问题'
    return
  }
  loading.value = true
  error.value = ''
  searched.value = true
  expanded.value = null
  try {
    const resp = await searchKb({
      query: query.value.trim(),
      top_k: topK.value,
      stock_code: stockCode.value.trim(),
      date_from: dateFrom.value.trim(),
    })
    result.value = resp.data ?? null
  } catch (e: any) {
    error.value = e?.response?.data?.msg || e?.message || '检索失败'
    result.value = null
  } finally {
    loading.value = false
  }
}

async function loadStats() {
  try {
    const resp = await getKbStats()
    stats.value = resp.data ?? null
  } catch {
    stats.value = null
  }
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

const operation = useOperationStore()

async function doReindex() {
  if (reindexing.value) return
  const opId = operation.start('重建研报知识库索引')
  reindexing.value = true
  error.value = ''
  try {
    const resp = await reindexKb({})
    const runId = resp.data?.run_id
    operation.updateProgress(opId, '索引中', `run_id=${runId}`)
    stopPolling()
    pollTimer = setInterval(async () => {
      const r = await getKbStats()
      stats.value = r.data ?? null
      const st = stats.value?.last_run?.status
      operation.updateProgress(opId, '索引中', st ?? '')
      if (st && st !== 'running') {
        stopPolling()
        reindexing.value = false
        if (st === 'failed') {
          operation.fail(opId, stats.value?.last_run?.note || '索引失败')
        } else {
          operation.complete(opId, `索引完成：${stats.value?.chunks ?? 0} 切片`)
        }
      }
    }, 2000)
  } catch (e: any) {
    reindexing.value = false
    stopPolling()
    const msg = e?.response?.status === 409
      ? '已有索引任务在运行'
      : (e?.response?.data?.msg || e?.message || '重建索引失败')
    operation.fail(opId, msg)
    error.value = msg
  }
}

function toggleExpand(chunkId: number) {
  expanded.value = expanded.value === chunkId ? null : chunkId
}

onMounted(loadStats)
onUnmounted(stopPolling)
</script>

<template>
  <div class="kb-page">
    <header class="kb-header">
      <h2>研报知识库</h2>
      <div class="kb-stats" data-test="kb-stats">
        <span>文档 {{ stats?.docs ?? '-' }}</span>
        <span>切片 {{ stats?.chunks ?? '-' }}</span>
        <span>已向量化 {{ stats?.embedded ?? '-' }}</span>
        <span v-if="stats?.last_run" data-test="kb-last-run">
          上次索引 {{ stats.last_run.status }}
          （{{ stats.last_run.docs }} 篇 / {{ stats.last_run.embedded }} 条）
        </span>
        <span v-else data-test="kb-last-run-empty">尚无索引记录</span>
        <button type="button" data-test="kb-reindex" :disabled="reindexing" @click="doReindex">
          {{ reindexing ? '索引中…' : '重建索引' }}
        </button>
      </div>
    </header>

    <section class="kb-search">
      <input
        v-model="query"
        data-test="kb-query"
        type="text"
        placeholder="提问，如：茅台2026Q2分产品收入结构怎样"
        @keyup.enter="doSearch"
      />
      <input v-model="stockCode" data-test="kb-stock" type="text" placeholder="限定股票（可选）" />
      <input v-model="dateFrom" data-test="kb-date" type="text" placeholder="起始日期 YYYY-MM-DD（可选）" />
      <select v-model.number="topK" data-test="kb-topk">
        <option v-for="n in [3, 5, 10, 20]" :key="n" :value="n">{{ n }} 条</option>
      </select>
      <button type="button" data-test="kb-search-btn" :disabled="loading" @click="doSearch">
        {{ loading ? '检索中…' : '检索' }}
      </button>
    </section>

    <p v-if="isFailure" class="kb-error" data-test="kb-error">{{ failureText }}</p>
    <p v-else-if="loading" class="kb-hint" data-test="kb-loading">检索中…</p>
    <section v-else-if="isAbstain" class="kb-abstain" data-test="kb-abstain">
      <h3 class="kb-abstain-title" data-test="kb-abstain-title">未找到依据</h3>
      <p class="kb-abstain-note" data-test="kb-abstain-note">{{ result?.note || '未找到足够依据，拒绝作答' }}</p>
      <p class="kb-abstain-reason" data-test="kb-abstain-reason">{{ abstainReason }}</p>
      <p v-if="relaxRounds > 0" class="kb-abstain-relax" data-test="kb-abstain-relax">
        已尝试放宽检索 {{ relaxRounds }} 轮（换关键词、降门槛）仍未达标
      </p>
      <p class="kb-abstain-tip" data-test="kb-abstain-tip">
        语料为券商研报摘要，未覆盖的问题不会作答；可换更具体的公司名/年份，或先在下方重建索引。
      </p>
    </section>
    <p v-else-if="isEmptyAnswer" class="kb-hint" data-test="kb-empty">没有检索到相关片段</p>
    <p v-else-if="!searched" class="kb-hint" data-test="kb-idle">
      输入问题后回车或点「检索」；语料为券商研报摘要 + 资讯
    </p>

    <div v-if="trace" class="kb-trace" data-test="kb-trace">
      <span>BM25 {{ trace.bm25_n }}</span>
      <span>向量 {{ trace.vector_n }}</span>
      <span>融合 {{ trace.fused_n }}</span>
      <span>重排 {{ trace.reranked_n }}</span>
      <span>provider={{ trace.provider }}</span>
      <span>reranker={{ trace.reranker }}</span>
      <span>bm25={{ trace.bm25_mode }}</span>
      <span v-if="trace.embedding_degraded" class="kb-warn">已降级为纯关键词</span>
    </div>

    <ul v-if="items.length" class="kb-list">
      <li v-for="it in items" :key="it.chunk_id" class="kb-item" data-test="kb-item">
        <div class="kb-item-head">
          <span class="kb-badge" data-test="kb-source-type">{{ sourceLabel(it.source.type) }}</span>
          <span v-if="it.source.stock_code" class="kb-code">{{ it.source.stock_code }}</span>
          <span class="kb-title">{{ it.source.title || '(无标题)' }}</span>
          <span class="kb-score">score {{ pct(it.score) }} / rerank {{ pct(it.rerank_score) }}</span>
        </div>
        <p class="kb-text" data-test="kb-text">{{ it.text }}</p>
        <div class="kb-item-foot">
          <span v-if="it.breadcrumb" class="kb-crumb" data-test="kb-breadcrumb">{{ it.breadcrumb }}</span>
          <a
            v-if="it.source.url"
            :href="it.source.url"
            target="_blank"
            rel="noopener"
            data-test="kb-url"
          >原文</a>
          <span v-if="it.source.published_at" class="kb-date">{{ it.source.published_at }}</span>
          <button type="button" data-test="kb-expand" @click="toggleExpand(it.chunk_id)">
            {{ expanded === it.chunk_id ? '收起引用' : '展开引用' }}
          </button>
        </div>
        <dl v-if="expanded === it.chunk_id" class="kb-cite" data-test="kb-cite">
          <dt>chunk_id</dt><dd>{{ it.chunk_id }}</dd>
          <dt>breadcrumb</dt><dd>{{ it.breadcrumb || '-' }}</dd>
          <dt>source.type</dt><dd>{{ it.source.type ?? '-' }}</dd>
          <dt>source.stock_code</dt><dd>{{ it.source.stock_code ?? '-' }}</dd>
          <dt>source.title</dt><dd>{{ it.source.title ?? '-' }}</dd>
          <dt>source.url</dt><dd>{{ it.source.url ?? '-' }}</dd>
          <dt>source.published_at</dt><dd>{{ it.source.published_at ?? '-' }}</dd>
        </dl>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.kb-page { padding: 16px 20px; }
.kb-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.kb-header h2 { margin: 0; font-size: 18px; }
.kb-stats { display: flex; align-items: center; gap: 12px; font-size: 12px; opacity: 0.85; }
.kb-search { display: flex; gap: 8px; margin: 14px 0; flex-wrap: wrap; }
.kb-search input[type='text'] { padding: 6px 10px; min-width: 180px; }
.kb-search input[data-test='kb-query'] { flex: 1; min-width: 260px; }
.kb-search button { padding: 6px 16px; cursor: pointer; }
.kb-hint { font-size: 13px; opacity: 0.75; }
.kb-error { font-size: 13px; color: #d9534f; }
/* 拒答态：**不是错误**（ok=true），所以用中性卡片而不是红字；与 .kb-error 的文案与样式都不同 */
.kb-abstain { border: 1px solid #d8d8d8; border-radius: 8px; padding: 14px 16px;
  background: #fafafa; display: flex; flex-direction: column; gap: 6px; }
.kb-abstain-title { margin: 0; font-size: 15px; font-weight: 600; }
.kb-abstain-note { margin: 0; font-size: 13px; }
.kb-abstain-reason { margin: 0; font-size: 12px; opacity: 0.75; }
.kb-abstain-relax { margin: 0; font-size: 12px; color: #8a6d3b; }
.kb-abstain-tip { margin: 0; font-size: 12px; opacity: 0.7; }
.kb-trace { display: flex; gap: 12px; flex-wrap: wrap; font-size: 12px; opacity: 0.8; margin-bottom: 10px; }
.kb-warn { color: #d9822b; }
.kb-list { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 12px; }
.kb-item { border: 1px solid rgba(128, 128, 128, 0.25); border-radius: 8px; padding: 10px 12px; }
.kb-item-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px; }
.kb-badge { background: rgba(64, 128, 255, 0.15); border-radius: 4px; padding: 1px 6px; }
.kb-title { font-weight: 600; }
.kb-score { margin-left: auto; opacity: 0.7; }
.kb-text { margin: 8px 0; font-size: 13px; line-height: 1.6; white-space: pre-wrap; }
.kb-item-foot { display: flex; align-items: center; gap: 10px; font-size: 12px; flex-wrap: wrap; }
.kb-crumb { opacity: 0.7; }
.kb-cite { margin: 8px 0 0; display: grid; grid-template-columns: 150px 1fr; gap: 2px 10px; font-size: 12px; }
.kb-cite dt { opacity: 0.6; }
.kb-cite dd { margin: 0; word-break: break-all; }
</style>
