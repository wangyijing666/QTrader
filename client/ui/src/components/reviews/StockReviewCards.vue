<script setup lang="ts">
defineOptions({ name: 'StockReviewCards' })
/**
 * 个股「日K × 分时」复盘卡片（spec 61 Phase 2）
 *
 * 为什么要有它：55-SPEC 的计划复盘只回答"止盈/止损位碰到没"，看不出**日内路径**
 * —— 高开低走与低开高走可以是同一根日K。本卡片把日K侧（均线排列/60日位置/量价形态）
 * 与分时侧（开盘方式/高低点出现时间/收盘vs均价/尾盘方向）并列，再用后端结合矩阵产出的
 * `pattern` 给结论；`plan_verdict` 降级成卡片上的一个徽标（不再是复盘的全部）。
 *
 * 数字全部由后端规则算出，卡片只呈现（LLM 叙述可选，独立成段）。
 *
 * 两个必须守住的边界（后端契约里明确会出现，踩过就白屏）：
 *   ① `intraday.path = "无分时数据"`：QMT 当天或该历史日没取到分时、或取到的不是该交易日
 *      （批量接口按 now() 过滤日期，见后端 `review_stock_day` 的逐只回退）→ 数值字段是 `null`
 *      → 一律显示 —，**不能显示 0**（0 会被读成"真的贴着均价"）
 *   ② `daily = {}` / `pattern = "无日K数据"`：停牌或次新股，缺什么显示 —，不崩不白屏
 */
import { computed } from 'vue'
import type { ReviewLevel, ReviewStockDay, ReviewStockItem } from '@/types'
import Card from '@/components/common/Card.vue'

const props = withDefaults(
  defineProps<{ stocks: ReviewStockDay | null; highlightIndustry?: string }>(),
  { highlightIndustry: '' },
)

/** pattern 六态配色 —— 这是**语义**配色，不是涨跌配色：
 *  健康=暖红（与项目"强"色同源）、两个风险态=深砖红/橙、超跌反弹=橙、回调/观望=灰。
 *  ⚠️「趋势健康」与「顶部预警」都在暖色系，只靠色相容易被看混 —— 风险态额外挂
 *  `.pattern-warn`（白色内描边 + 字距）用**形状线索**兜住色觉差异与截图压缩。 */
const PATTERN_COLOR: Record<string, string> = {
  趋势健康: '#e74c3c',
  顶部预警: '#c0392b',
  派发嫌疑: '#d35400',
  超跌反弹: '#e67e22',
  缩量回调: '#7f8c8d',
  中性观望: '#95a5a6',
}
const PATTERN_FALLBACK = '#95a5a6'
const PATTERN_WARN = ['顶部预警', '派发嫌疑']

/** verdict 四态（与 ReviewPage 的 VERDICT_META、后端 plan_review.VERDICT_LABEL 同源；
 *  改一处必须同步另两处，否则同一结论在页面上会有两套说法） */
const VERDICT_META: Record<string, { label: string; color: string }> = {
  triggered: { label: '触及', color: '#e67e22' },
  deviation: { label: '偏离', color: '#d35400' },
  not_triggered: { label: '未触及', color: '#7f8c8d' },
  no_data: { label: '无数据', color: '#95a5a6' },
}

const items = computed<ReviewStockItem[]>(() => props.stocks?.items || [])
const warnings = computed<string[]>(() => props.stocks?.warnings || [])
const byPatternText = computed(() =>
  Object.entries(props.stocks?.by_pattern || {})
    .filter(([k]) => !!k)
    .map(([k, v]) => `${k} ${v}`)
    .join(' · '),
)

/** 涨跌幅 → 样式类（红涨绿跌，与 MarketReviewPanel 一致）；0/缺值不着色 */
function cls(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v) || v === 0) return 'flat'
  return v > 0 ? 'up' : 'down'
}

function num(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return v.toFixed(digits)
}

function pct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(digits)}%`
}

/** 0~1 的占比 → 百分数（量能时段分布）；缺值 — */
function ratioPct(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${(v * 100).toFixed(0)}%`
}

function patternColor(p: string): string {
  return PATTERN_COLOR[p] || PATTERN_FALLBACK
}

function isWarn(p: string): boolean {
  return PATTERN_WARN.includes(p)
}

function verdictOf(it: ReviewStockItem): { label: string; color: string } {
  const m = VERDICT_META[it.plan_verdict]
  // 未知 verdict 原样显示兜底：后端加态时前端不至于变成空白
  return m || { label: it.plan_verdict || '—', color: '#95a5a6' }
}

/** 站上的均线（后端给的是 `["ma20"]` 小写键，展示用大写 MA20） */
function aboveMa(it: ReviewStockItem): string {
  return (it.daily?.above_ma || []).map((k) => String(k).toUpperCase()).join('/')
}

/** 无分时（历史日不可回补时会很常见）：用于给路径那格补一句原因，避免被当成 bug */
function noIntraday(it: ReviewStockItem): boolean {
  return !it.intraday?.path || it.intraday.path === '无分时数据'
}

/** 支撑/压力已由后端按"由近到远"排好并各取 3 —— 前端再 slice 一次是防旧数据行数超标 */
function levels(list: ReviewLevel[] | undefined): ReviewLevel[] {
  return (list || []).slice(0, 3)
}
</script>

<template>
  <div class="sr-panel">
    <Card title="个股复盘（日K × 分时）">
      <template #extra>
        <span class="hint">
          {{ stocks?.date || '—' }} · 共 {{ items.length }} 只
          <template v-if="byPatternText"> · {{ byPatternText }}</template>
        </span>
      </template>

      <!-- 空态：给下一步动作（定时任务 / 立即复盘），不留白屏 -->
      <div v-if="!items.length" class="sr-empty">
        该日还没有个股复盘 —— 定时任务「盘后复盘」每交易日 15:50 生成（大盘 / 板块 / 个股三层一起跑），
        也可点右上角「立即复盘」。
        <br />
        补算较早的交易日同样可行（历史分时实测可回溯，日K 可回溯 3 年以上）；
        若某一只分时侧全是 —，说明该日 QMT 没取到 1m 数据或取到的不是该交易日（已被后端守卫丢弃）。
      </div>

      <div v-else class="sr-list">
        <div
          v-for="it in items"
          :key="it.trade_date + it.stock_code"
          class="sr-card"
          :class="{ hl: !!highlightIndustry && it.industry === highlightIndustry }"
        >
          <!-- 头部：代码 / 名称 / 行业 / pattern / 计划 verdict -->
          <div class="sr-head">
            <span class="sr-code">{{ it.stock_code }}</span>
            <span class="sr-name">{{ it.stock_name || '—' }}</span>
            <span v-if="it.industry" class="sr-industry">{{ it.industry }}</span>
            <span
              class="badge"
              :class="{ 'pattern-warn': isWarn(it.pattern) }"
              :style="{ background: patternColor(it.pattern) }"
            >{{ it.pattern || '—' }}</span>
            <span class="badge" :style="{ background: verdictOf(it).color }">
              计划{{ verdictOf(it).label }}
            </span>
          </div>

          <div class="sr-reason">{{ it.pattern_reason || '—' }}</div>

          <!-- 日K侧 -->
          <div class="sr-line">
            <span class="sr-tag">日K</span>
            <span v-if="it.daily?.as_of && it.daily.as_of !== it.trade_date" class="kv">最近日 K 截止 {{ it.daily.as_of }}</span>
            <span class="kv">收 <b :class="cls(it.daily?.chg_pct)">{{ num(it.daily?.close) }}</b>
              <b :class="cls(it.daily?.chg_pct)">{{ pct(it.daily?.chg_pct) }}</b></span>
            <span class="kv">均线 {{ it.daily?.ma_state || '—' }}
              <i v-if="aboveMa(it)" class="muted">（站上 {{ aboveMa(it) }}）</i></span>
            <span class="kv">60日位置 {{ num(it.daily?.pos_60d, 1) }}%</span>
            <span class="kv">量比 {{ num(it.daily?.vol_ratio) }}
              <i class="muted">{{ it.daily?.volume_pattern || '' }}</i></span>
            <span class="kv">振幅 {{ num(it.daily?.amplitude) }}%</span>
            <span class="kv">收盘位置 {{ num(it.daily?.close_position, 1) }}%</span>
            <span class="kv">缺口 <b :class="cls(it.daily?.gap_pct)">{{ pct(it.daily?.gap_pct) }}</b></span>
          </div>

          <!-- 分时侧 -->
          <div class="sr-line">
            <span class="sr-tag">分时</span>
            <span class="kv">路径 {{ it.intraday?.path || '—' }}
              <i v-if="noIntraday(it)" class="muted">（该日未取到分时）</i>
              <i v-else-if="it.intraday?.note" class="muted">（{{ it.intraday.note }}）</i></span>
            <span class="kv">开盘 <b :class="cls(it.intraday?.open_chg)">{{ pct(it.intraday?.open_chg) }}</b></span>
            <span class="kv">最高 {{ num(it.intraday?.high) }}<i class="muted">@{{ it.intraday?.high_time || '—' }}</i></span>
            <span class="kv">最低 {{ num(it.intraday?.low) }}<i class="muted">@{{ it.intraday?.low_time || '—' }}</i></span>
            <span class="kv">均价 {{ num(it.intraday?.vwap) }}
              <b :class="cls(it.intraday?.close_vs_vwap)">收盘偏离 {{ pct(it.intraday?.close_vs_vwap) }}</b></span>
            <span class="kv">尾盘 <b :class="cls(it.intraday?.tail_dir)">{{ pct(it.intraday?.tail_dir) }}</b></span>
            <span class="kv">量能 早盘 {{ ratioPct(it.intraday?.head_amt_ratio) }} /
              尾盘 {{ ratioPct(it.intraday?.tail_amt_ratio) }}</span>
          </div>

          <!-- 次日关键价位 -->
          <div class="sr-line">
            <span class="sr-tag">价位</span>
            <span class="kv">支撑
              <template v-if="levels(it.levels?.support).length">
                <span
                  v-for="l in levels(it.levels?.support)"
                  :key="'s' + l.label + l.price"
                  class="lv"
                >{{ l.label }} <b>{{ num(l.price) }}</b></span>
              </template>
              <i v-else class="muted">—</i>
            </span>
            <span class="kv">压力
              <template v-if="levels(it.levels?.resistance).length">
                <span
                  v-for="l in levels(it.levels?.resistance)"
                  :key="'r' + l.label + l.price"
                  class="lv"
                >{{ l.label }} <b>{{ num(l.price) }}</b></span>
              </template>
              <i v-else class="muted">—</i>
            </span>
          </div>

          <p v-if="it.narrative" class="sr-narrative">{{ it.narrative }}</p>
        </div>
      </div>
    </Card>

    <div v-if="warnings.length" class="warn">
      部分个股降级：{{ warnings.join('；') }}
    </div>
    <div class="note">
      新复盘的均线、区间位置和量比取自通达信日线。分时按证券和交易日核对，
      数据不齐时标出缺失。形态和关键价位由规则计算。
    </div>
  </div>
</template>

<style scoped>
.sr-panel { display: flex; flex-direction: column; gap: var(--space-3); }
.hint { font-size: var(--text-xs); color: var(--color-text-muted); }
.note { font-size: var(--text-xs); color: var(--color-text-muted); line-height: 1.7; margin-top: 8px; }
.sr-empty {
  text-align: center; color: var(--color-text-muted); padding: 18px 0;
  line-height: 1.9; font-size: var(--text-sm);
}
.warn {
  font-size: var(--text-xs); color: #b7791f; background: #fefcbf;
  border-radius: var(--radius-md); padding: 6px 10px;
}
.up { color: #e74c3c; }
.down { color: #27ae60; }
.flat { color: var(--color-text-secondary); }
.muted { color: var(--color-text-muted); font-style: normal; }

.sr-list { display: flex; flex-direction: column; gap: var(--space-3); }
.sr-card {
  border: 1px solid var(--color-border-light); border-radius: var(--radius-md);
  padding: 8px 10px; background: var(--color-surface);
}
/* 与板块榜联动的行业：浅色底 + 左侧色条（与 MarketReviewPanel 的 .hl 同款语言） */
.sr-card.hl { border-left: 3px solid var(--color-primary); background: var(--color-primary-bg); }

.sr-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.sr-code { font-family: var(--font-mono); font-size: var(--text-xs); color: var(--color-text-secondary); }
.sr-name { font-size: var(--text-sm); font-weight: 600; }
.sr-industry {
  font-size: var(--text-xs); color: var(--color-text-muted);
  border: 1px solid var(--color-border); border-radius: var(--radius-sm); padding: 0 6px;
}
.badge {
  display: inline-block; padding: 1px 8px; border-radius: var(--radius-sm);
  color: #fff; font-size: var(--text-xs); font-weight: 600; white-space: nowrap;
}
/* 风险态（顶部预警/派发嫌疑）除色相外再给白色内描边 —— 与「趋势健康」同为暖色时不靠色相区分 */
.badge.pattern-warn { box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.85); letter-spacing: 0.5px; }

.sr-reason { font-size: var(--text-xs); color: var(--color-text-secondary); line-height: 1.7; margin-top: 6px; }
.sr-line {
  display: flex; flex-wrap: wrap; gap: 2px 14px; margin-top: 6px;
  font-size: var(--text-xs); color: var(--color-text-secondary); align-items: baseline;
}
.sr-tag { flex-shrink: 0; font-weight: 600; color: var(--color-text); }
.kv { white-space: nowrap; }
.kv b { font-variant-numeric: tabular-nums; }
.lv { margin-right: 8px; }
.lv b { font-variant-numeric: tabular-nums; color: var(--color-text); }
.sr-narrative {
  font-size: var(--text-sm); line-height: 1.9; color: var(--color-text);
  margin: 8px 0 0; white-space: pre-wrap;
}
</style>
