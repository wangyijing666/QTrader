<script setup lang="ts">
/**
 * WatchlistSection - 自选股列表展示
 * 从 HoldingsPage 提取，自选股表格+行情+分时图
 */
import Card from '@/components/common/Card.vue'
import MiniSparkline from '@/components/chart/MiniSparkline.vue'
import type { Quote } from '@/types'

defineProps<{
  /** 自选股代码列表 */
  codes: string[]
  /** 自选股行情 */
  quotes: Record<string, Quote>
  /** 分时价格数据 */
  intradayData: Record<string, number[]>
  /** 正在加载分时的代码集合 */
  loadingCodes: Set<string>
}>()

const emit = defineEmits<{
  /** 点击行跳转详情 */
  'go-to-stock': [code: string]
  /** 鼠标悬停加载分时 */
  'load-intraday': [code: string]
  /** 移除自选 */
  'remove': [code: string]
}>()

function changeClass(v: number | undefined | null) {
  if (v == null) return ''
  return v >= 0 ? 'up' : 'down'
}

function fmtPrice(v: number | undefined | null, digits = 2): string {
  return v != null && v > 0 ? v.toFixed(digits) : '--'
}

function fmtSigned(v: number | undefined | null): string {
  if (v == null) return '--'
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}`
}

function fmtPct(v: number | undefined | null): string {
  if (v == null) return '--'
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
}

function fmtAmount(v: number | undefined | null): string {
  if (v == null || v <= 0) return '--'
  if (v >= 1e8) return (v / 1e8).toFixed(2) + '亿'
  if (v >= 1e4) return (v / 1e4).toFixed(0) + '万'
  return v.toFixed(2)
}
</script>

<template>
  <Card title="自选股" class="watchlist-card">
    <!-- 空状态 -->
    <div v-if="codes.length === 0" class="wl-empty">
      在个股详情页点击「自选」按钮加入关注
    </div>
    <!-- 表格 -->
    <div v-if="codes.length > 0" class="wl-table-wrap">
      <table class="wl-table">
        <thead>
          <tr>
            <th>股票</th>
            <th class="th-c">分时</th>
            <th class="th-r">现价</th>
            <th class="th-r">涨跌幅</th>
            <th class="th-r">涨跌额</th>
            <th class="th-r">今开</th>
            <th class="th-r">最高</th>
            <th class="th-r">最低</th>
            <th class="th-r">昨收</th>
            <th class="th-r">成交额</th>
            <th class="th-r">换手率</th>
            <th class="th-r">总市值</th>
            <th class="th-c">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="code in codes" :key="code" class="wl-tr" tabindex="0" role="link"
            :aria-label="`查看 ${quotes[code]?.name || code} ${code} 详情`"
            @click="emit('go-to-stock', code)"
            @keydown.enter.self.prevent="emit('go-to-stock', code)"
            @mouseenter="emit('load-intraday', code)">
            <td>
              <div class="wl-td-name">{{ quotes[code]?.name || '--' }}</div>
              <div class="wl-td-code">{{ code }}</div>
            </td>
            <td class="th-c">
              <MiniSparkline v-if="intradayData[code]?.length" :prices="intradayData[code]" :pre-close="quotes[code]?.last_close ?? undefined" />
              <div v-else-if="loadingCodes.has(code)" class="sparkline-loading">
                <div class="spinner-mini"></div>
              </div>
              <span v-else class="sparkline-na" @mouseenter.stop="emit('load-intraday', code)">--</span>
            </td>
            <td class="mono-r" :class="changeClass(quotes[code]?.change)">
              {{ fmtPrice(quotes[code]?.last_price) }}
            </td>
            <td class="mono-r" :class="changeClass(quotes[code]?.change_pct)">
              {{ fmtPct(quotes[code]?.change_pct) }}
            </td>
            <td class="mono-r" :class="changeClass(quotes[code]?.change)">
              {{ fmtSigned(quotes[code]?.change) }}
            </td>
            <td class="mono-r">{{ fmtPrice(quotes[code]?.open) }}</td>
            <td class="mono-r">{{ fmtPrice(quotes[code]?.high) }}</td>
            <td class="mono-r">{{ fmtPrice(quotes[code]?.low) }}</td>
            <td class="mono-r">{{ fmtPrice(quotes[code]?.last_close) }}</td>
            <td class="mono-r">{{ fmtAmount(quotes[code]?.amount) }}</td>
            <td class="mono-r">{{ quotes[code]?.turnover_rate ? quotes[code].turnover_rate.toFixed(2) + '%' : '--' }}</td>
            <td class="mono-r">{{ quotes[code]?.market_cap ? quotes[code].market_cap.toFixed(2) + '亿' : '--' }}</td>
            <td class="th-c">
              <button type="button" class="btn-wl-remove" :aria-label="`从自选移除 ${quotes[code]?.name || code}`" @click.stop="emit('remove', code)">移除</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </Card>
</template>

<style scoped>
.watchlist-card { margin-top: 0; }
.wl-empty { text-align: center; padding: 32px; color: #999; font-size: 13px; }
.wl-table-wrap { overflow-x: auto; }
.wl-table { width: 100%; border-collapse: collapse; font-size: 13px; white-space: nowrap; }
.wl-table th { text-align: left; padding: 8px 8px; color: #999; font-weight: 500; border-bottom: 1px solid #eee; font-size: 12px; }
.th-c { text-align: center !important; }
.th-r { text-align: right !important; }
.wl-table td { padding: 8px 8px; border-bottom: 1px solid #f5f5f5; }
.wl-tr { cursor: pointer; transition: background 0.15s; }
.wl-tr:hover { background: #f8f9fc; }
.wl-td-name { font-weight: 500; color: #333; }
.wl-td-code { font-size: 12px; color: #999; }
.mono-r { text-align: right; font-variant-numeric: tabular-nums; }
.up { color: #b42318; }
.down { color: #157347; }
.btn-wl-remove { min-height: 28px; padding: 4px 10px; border: 1px solid #eee; border-radius: 3px; background: #fff; color: #999; font-size: 11px; cursor: pointer; }
.btn-wl-remove:hover { border-color: #ef4444; color: #ef4444; }
.sparkline-loading { display: flex; align-items: center; justify-content: center; height: 28px; }
.spinner-mini { width: 14px; height: 14px; border: 2px solid #ddd; border-top-color: #666; border-radius: 50%; animation: spin 0.6s linear infinite; }
.sparkline-na { color: #ccc; cursor: pointer; font-size: 12px; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
