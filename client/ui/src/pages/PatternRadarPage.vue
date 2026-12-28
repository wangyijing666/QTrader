<script setup lang="ts">
defineOptions({ name: 'PatternRadarPage' })
/**
 * 形态雷达页 — TA-Lib K 线形态全市场扫描（spec 02-14）
 *
 * 上表：各形态命中统计（看涨/看跌/合计/强信号），点击形态行加载该形态个股列表；
 * 下表：选中形态的个股（代码/名称/收盘/涨跌/强度/方向），代码点击进入个股详情。
 * 日期选择器回溯历史交易日（默认最新）；刷新按钮强制重算。
 */
import { ref, nextTick, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { fetchPatterns, fetchPatternDetail } from '@/api/patterns'
import type { PatternScanResult, PatternDetail } from '@/api/patterns'
import { useOperationStore } from '@/stores/operation'
import Card from '@/components/common/Card.vue'

const opStore = useOperationStore()

const router = useRouter()
const date = ref('')
const scan = ref<PatternScanResult | null>(null)
const detail = ref<PatternDetail | null>(null)
const selected = ref('')
const loading = ref(false)
const loadingDetail = ref(false)
const errMsg = ref('')
const detailRef = ref<{ $el: HTMLElement } | null>(null)

function dirText(d: string): string {
  return d === 'bullish' ? '看涨' : d === 'bearish' ? '看跌' : '中性'
}

function dirClass(d: string): string {
  return d === 'bullish' ? 'dir-up' : d === 'bearish' ? 'dir-down' : 'dir-neutral'
}

async function loadScan(refresh = false) {
  loading.value = true
  errMsg.value = ''
  const opId = opStore.start(refresh ? '正在刷新K线形态扫描' : '正在加载K线形态数据', 'ui')
  try {
    const r = await fetchPatterns(date.value || undefined, refresh)
    if (r.code === 200) {
      scan.value = r.data
      if (!date.value && r.data.date) date.value = r.data.date
      opStore.complete(opId, '形态扫描完成')
    } else {
      errMsg.value = r.msg || '加载失败'
      opStore.fail(opId, r.msg || '加载失败')
    }
  } catch (e: any) {
    errMsg.value = '加载失败: ' + (e.message || '')
    opStore.fail(opId, '加载失败: ' + (e.message || ''))
  } finally {
    loading.value = false
  }
}

async function selectPattern(func: string) {
  selected.value = func
  loadingDetail.value = true
  errMsg.value = ''
  try {
    const r = await fetchPatternDetail(func, date.value || undefined)
    if (r.code === 200) {
      detail.value = r.data
      // 加载完成后自动滚动到下方形态个股窗口（避免用户手动下滑）
      await nextTick()
      detailRef.value?.$el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    } else {
      errMsg.value = r.msg || '加载失败'
    }
  } catch (e: any) {
    errMsg.value = '加载失败: ' + (e.message || '')
  } finally {
    loadingDetail.value = false
  }
}

function onDateChange() {
  // 切换日期：清空表格再加载，让切换立即生效可见
  scan.value = null
  detail.value = null
  selected.value = ''
  loadScan()
}

function refreshScan() {
  // 刷新当前日期：保留旧表格不清空，转圈等同步扫描完成
  detail.value = null
  selected.value = ''
  loadScan(true)
}

function gotoStock(code: string) {
  router.push(`/stock/${code}`)
}

onMounted(() => loadScan())
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h2 class="page-title">形态雷达</h2>
      <div class="controls">
        <input v-model="date" type="date" class="date-input" @change="onDateChange" />
        <button class="btn" :disabled="loading" @click="refreshScan">
          {{ loading ? '扫描中…' : '刷新' }}
        </button>
      </div>
    </div>

    <div v-if="errMsg" class="err-msg">{{ errMsg }}</div>

    <Card v-if="scan" title="K 线形态命中统计">
      <template #extra>
        <span class="summary">
          扫描日 {{ scan.date }} · {{ scan.scanned }} 只 · 命中 {{ scan.total }} 种形态
        </span>
      </template>
      <table class="tbl">
        <thead>
          <tr>
            <th>形态</th>
            <th>方向</th>
            <th class="num">看涨</th>
            <th class="num">看跌</th>
            <th class="num">合计</th>
            <th class="num">强信号</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="p in scan.patterns"
            :key="p.func"
            class="row-click"
            :class="{ active: p.func === selected }"
            @click="selectPattern(p.func)"
          >
            <td>{{ p.name }}<span class="func" :title="p.func">{{ p.func }}</span></td>
            <td><span :class="['dir', dirClass(p.direction)]">{{ dirText(p.direction) }}</span></td>
            <td class="num up">{{ p.bullish_count }}</td>
            <td class="num down">{{ p.bearish_count }}</td>
            <td class="num">{{ p.count }}</td>
            <td class="num">{{ p.strong }}</td>
          </tr>
          <tr v-if="!scan.patterns.length">
            <td colspan="6" class="empty">当日无形态命中（或日K数据未采集）</td>
          </tr>
        </tbody>
      </table>
    </Card>

    <Card ref="detailRef" v-if="detail" :title="`${detail.name}（${detail.func}）`">
      <template #extra>
        <span class="summary">扫描日 {{ detail.date }} · {{ detail.total }} 只</span>
      </template>
      <table class="tbl">
        <thead>
          <tr>
            <th>代码</th>
            <th>名称</th>
            <th class="num">收盘价</th>
            <th class="num">涨跌幅</th>
            <th class="num">强度</th>
            <th>方向</th>
            <th>日期</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="it in detail.items"
            :key="it.code"
            class="row-click"
            @click="gotoStock(it.code)"
          >
            <td>{{ it.code }}</td>
            <td>{{ it.name || '—' }}</td>
            <td class="num">{{ it.close.toFixed(2) }}</td>
            <td :class="['num', it.change_pct >= 0 ? 'up' : 'down']">
              {{ it.change_pct > 0 ? '+' : '' }}{{ it.change_pct.toFixed(2) }}%
            </td>
            <td class="num">{{ it.strength }}</td>
            <td>
              <span :class="['dir', it.signal_dir === 'bullish' ? 'dir-up' : 'dir-down']">
                {{ it.signal_dir === 'bullish' ? '看涨' : '看跌' }}
              </span>
            </td>
            <td>{{ it.signal_date }}</td>
          </tr>
          <tr v-if="loadingDetail">
            <td colspan="7" class="empty">加载中…</td>
          </tr>
          <tr v-else-if="!detail.items.length">
            <td colspan="7" class="empty">该形态当日无个股命中</td>
          </tr>
        </tbody>
      </table>
    </Card>

    <Card v-else-if="scan && scan.patterns.length && !detail" title="形态个股">
      <div class="empty">点击上方形态行查看该形态的个股列表</div>
    </Card>
  </div>
</template>

<style scoped>
.page-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: var(--space-4);
}
.page-title {
  font-size: var(--text-lg);
  font-weight: 700;
  margin: 0;
}
.controls {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}
.date-input {
  background: var(--color-surface);
  border: 1px solid var(--color-border);
  color: var(--color-text);
  border-radius: var(--radius-md);
  padding: 6px 10px;
  font-size: var(--text-sm);
  font-family: inherit;
}
.btn {
  background: var(--color-primary);
  color: #fff;
  border: none;
  border-radius: var(--radius-md);
  padding: 7px 16px;
  font-size: var(--text-sm);
  font-family: inherit;
  cursor: pointer;
  transition: var(--transition-base);
}
.btn:hover:not(:disabled) {
  opacity: 0.85;
}
.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.err-msg {
  color: var(--color-danger, #f56c6c);
  margin-bottom: var(--space-3);
  font-size: var(--text-sm);
}
.summary {
  font-size: var(--text-sm);
  color: var(--color-text-secondary, #8b8b9e);
  font-weight: 400;
}
.tbl {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-sm);
}
.tbl th {
  text-align: left;
  padding: 10px 14px;
  color: var(--color-text-secondary, #8b8b9e);
  font-weight: 600;
  border-bottom: 1px solid var(--color-border);
  white-space: nowrap;
}
.tbl th.num {
  text-align: right;
}
.tbl td {
  padding: 10px 14px;
  border-bottom: 1px solid var(--color-border);
  white-space: nowrap;
}
.tbl tbody tr:last-child td {
  border-bottom: none;
}
.row-click {
  cursor: pointer;
  transition: background var(--transition-fast);
}
.row-click:hover {
  background: var(--color-sidebar-hover, rgba(255, 255, 255, 0.04));
}
.row-click.active {
  background: var(--color-primary-bg, rgba(26, 115, 232, 0.12));
}
.func {
  margin-left: 8px;
  font-size: 11px;
  color: var(--color-text-secondary, #8b8b9e);
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  display: inline-block;
  vertical-align: middle;
}
.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.up {
  color: #f56c6c;
}
.down {
  color: #2ecc71;
}
.dir {
  display: inline-block;
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  font-size: 12px;
}
.dir-up {
  color: #f56c6c;
  background: rgba(245, 108, 108, 0.12);
}
.dir-down {
  color: #2ecc71;
  background: rgba(46, 204, 113, 0.12);
}
.dir-neutral {
  color: var(--color-text-secondary, #8b8b9e);
  background: rgba(139, 139, 158, 0.12);
}
.empty {
  text-align: center;
  color: var(--color-text-secondary, #8b8b9e);
  padding: 24px 0;
}
</style>
