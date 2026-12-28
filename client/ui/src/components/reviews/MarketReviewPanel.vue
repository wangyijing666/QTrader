<script setup lang="ts">
defineOptions({ name: 'MarketReviewPanel' })
/**
 * 大盘 + 板块复盘面板（spec 61 Phase 1）
 *
 * 为什么要有它：55-SPEC 的复盘只回答"我的计划止盈/止损位有没有被碰到"，
 * 无法回答"今天是市场拖累还是个股自身弱"。本面板补上第一、二层：
 *   指数（官方口径）→ 广度（涨跌家数/中位数/等权/量能）→ 情绪（涨停/炸板/连板）→ 板块（行业等权排名）
 *
 * 数字全部由后端规则算出（可回溯、可复现）；`narrative` 是可选的 LLM 叙述，
 * 只解读数字、不改数字 —— 但它可能与表格不一致（模型幻觉），故叙述**抬头即声明来源**，
 * 并附口径标注，避免用户把叙述当成权威。
 */
import { computed, ref } from 'vue'
import type {
  ReviewBreadth, ReviewIndexItem, MarketReview, ReviewSectorItem,
  ReviewSectorRanking, ReviewSentiment,
} from '@/types'
import Card from '@/components/common/Card.vue'

/** `highlightIndustries`（spec 61 Phase 2）：由个股复盘卡片的行业去重后传入，
 *  在板块榜里标出"今天有持仓/复盘对象的行业" —— 让"板块强不强"和"我的票所在板块"对上号。
 *  不传时行为与 Phase 1 完全一致（空数组 → 无行命中） */
const props = withDefaults(
  defineProps<{ market: MarketReview | null; highlightIndustries?: string[] }>(),
  { highlightIndustries: () => [] },
)

const sectorTab = ref<'top' | 'bottom'>('top')

const TONE_COLOR: Record<string, string> = {
  普涨: '#e74c3c',
  普跌: '#27ae60',
  结构分化: '#e67e22',
  指数失真: '#8e44ad',
  缩量整理: '#7f8c8d',
}

const hasData = computed(() => !!props.market?.date)
const breadth = computed<ReviewBreadth>(() => props.market?.breadth || {})
const sentiment = computed<ReviewSentiment>(() => props.market?.sentiment || {})
const indices = computed<ReviewIndexItem[]>(() => props.market?.indices || [])
const sectors = computed<ReviewSectorRanking>(() => props.market?.sectors || {})
const sectorRows = computed<ReviewSectorItem[]>(() => {
  // 后端 ranking 恒按涨幅降序：涨幅榜直接用；跌幅榜后端给的是"末尾 k 个"（仍降序），
  // 反转后**最弱在最上**，符合"看谁最惨"的阅读习惯
  if (sectorTab.value === 'top') return sectors.value.top || []
  return (sectors.value.bottom || []).slice().reverse()
})
const toneColor = computed(() => TONE_COLOR[props.market?.tone || ''] || '#7f8c8d')

/** 涨跌幅 → 样式类（红涨绿跌）；无前收（null）不着色 */
function cls(v: number | null | undefined): string {
  if (v === null || v === undefined || v === 0) return 'flat'
  return v > 0 ? 'up' : 'down'
}

function pct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(digits)}%`
}

function num(v: number | null | undefined, digits = 0): string {
  if (v === null || v === undefined) return '—'
  return v.toFixed(digits)
}

function yi(v: number | null | undefined): string {
  if (!v) return '—'
  return `${(v / 1e8).toFixed(0)} 亿`
}

function ratioPct(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—'
  return `${(v * 100).toFixed(0)}%`
}

/** 该行业是否在"个股复盘的行业"里（Phase 2 联动高亮） */
function hitIndustry(name: string): boolean {
  return props.highlightIndustries.includes(name)
}
</script>

<template>
  <div class="mr-panel">
    <!-- 无数据：空态引导，不留白屏 -->
    <Card v-if="!hasData" title="大盘与板块">
      <div class="empty">
        该日还没有大盘/板块复盘。交易日收盘后，日线入库齐备时生成。
      </div>
    </Card>

    <template v-else>
      <!-- 定调 -->
      <Card title="收盘定调">
        <template #extra>
          <span class="hint">{{ market?.date }} · 日终规则判定（非 LLM，收盘后固定）</span>
        </template>
        <div class="tone-row">
          <span class="tone-badge" :style="{ background: toneColor }">{{ market?.tone }}</span>
          <span class="tone-reason">{{ market?.tone_reason }}</span>
        </div>

        <!-- 指数 -->
        <div v-if="indices.length" class="idx-strip">
          <div v-for="i in indices" :key="i.code" class="idx-card">
            <div class="idx-name">{{ i.name }}</div>
            <div class="idx-close" :class="cls(i.change_pct)">{{ num(i.close, 2) }}</div>
            <div class="idx-chg" :class="cls(i.change_pct)">{{ pct(i.change_pct) }}</div>
            <div class="hint">{{ i.source === 'tdx' ? '通达信日线' : '历史归档' }}</div>
          </div>
        </div>
        <p v-else class="note">该日暂无指数收盘数据。</p>

        <!-- 广度 -->
        <div class="stat-grid">
          <div class="stat">
            <span class="k">涨跌家数</span>
            <span class="v"><b class="up">{{ breadth.up ?? '—' }}</b> /
              <b class="down">{{ breadth.down ?? '—' }}</b>
              <i class="muted">（平 {{ breadth.flat ?? '—' }}）</i></span>
          </div>
          <div class="stat">
            <span class="k">上涨家数占比</span>
            <span class="v">{{ ratioPct(breadth.up_ratio) }}</span>
          </div>
          <div class="stat">
            <span class="k">个股中位数</span>
            <span class="v" :class="cls(breadth.median_chg)">{{ pct(breadth.median_chg) }}</span>
          </div>
          <div class="stat">
            <span class="k">等权涨跌</span>
            <span class="v" :class="cls(breadth.equal_weight_chg)">{{ pct(breadth.equal_weight_chg) }}</span>
          </div>
          <div class="stat">
            <span class="k">大涨 / 大跌</span>
            <span class="v"><b class="up">{{ breadth.gt5 ?? '—' }}</b> /
              <b class="down">{{ breadth.lt_minus5 ?? '—' }}</b>
              <i class="muted">（±5%）</i></span>
          </div>
          <div class="stat">
            <span class="k">成交额</span>
            <span class="v">{{ yi(breadth.amount_total) }}
              <i class="muted">/ 5日均 {{ yi(breadth.amount_ma5) }}
                （{{ breadth.amount_ratio ?? '—' }} 倍）</i></span>
          </div>
          <div class="stat">
            <span class="k">涨停 / 跌停 / 炸板</span>
            <span class="v"><b class="up">{{ sentiment.limit_up ?? '—' }}</b> /
              <b class="down">{{ sentiment.limit_down ?? '—' }}</b> /
              <b class="broken">{{ sentiment.broken ?? '—' }}</b></span>
          </div>
          <div class="stat">
            <span class="k">最高连板</span>
            <span class="v">{{ sentiment.max_streak ?? '—' }} 板
              <i class="muted">{{ sentiment.max_streak_code || '' }}（昨日涨停
                {{ sentiment.prev_limit_up ?? '—' }}，{{ sentiment.trend === 'up' ? '升温'
                  : sentiment.trend === 'down' ? '降温' : '持平' }}）</i></span>
          </div>
        </div>
      </Card>

      <!-- 板块 -->
      <Card title="板块表现">
        <template #extra>
          <span class="hint">
            共 {{ sectors.n_industries ?? 0 }} 个行业 ·
            <button type="button" class="tab" :class="{ on: sectorTab === 'top' }"
                    @click="sectorTab = 'top'">涨幅前 10</button>
            <button type="button" class="tab" :class="{ on: sectorTab === 'bottom' }"
                    @click="sectorTab = 'bottom'">跌幅前 10</button>
          </span>
        </template>
        <!-- 横向可滚：右栏（AI 助手）展开时内容区只有 ~437px，7 列表格会溢出并裁掉
             「成交额」列且**没有滚动条**（实测 cardScrollW 494 > cardClientW 437） -->
        <div class="tbl-wrap">
          <table class="tbl">
            <thead>
              <tr>
                <th>行业</th><th class="num">等权涨跌</th><th class="num">上涨占比</th>
                <th class="num">5日动量</th><th class="num">成分</th><th>龙头</th>
                <th class="num">成交额</th>
              </tr>
          </thead>
          <tbody>
            <tr v-for="s in sectorRows" :key="s.industry" :class="{ hl: hitIndustry(s.industry) }">
              <td class="name">{{ s.industry }}</td>
              <td class="num" :class="cls(s.chg)">{{ pct(s.chg) }}</td>
              <td class="num">{{ ratioPct(s.up_ratio) }}</td>
              <td class="num" :class="cls(s.momentum_5d)">{{ pct(s.momentum_5d) }}</td>
              <td class="num muted">{{ s.n }}</td>
              <td class="leader">{{ s.leader_name || '—' }}
                <span :class="cls(s.leader_chg)">{{ pct(s.leader_chg) }}</span></td>
              <td class="num muted">{{ yi(s.amount) }}</td>
            </tr>
            <tr v-if="!sectorRows.length">
              <td colspan="7" class="empty">该日无板块数据（行业映射或日K缺失）</td>
            </tr>
          </tbody>
          </table>
        </div>
      </Card>

      <!-- LLM 叙述（可选） -->
      <Card v-if="market?.narrative" title="复盘叙述（AI 解读）">
        <template #extra><span class="hint">仅解读上表数字，不参与计算</span></template>
        <p class="narrative">{{ market?.narrative }}</p>
        <div class="note">
          叙述由 LLM 生成，可能与上表数字不一致；请以上表为准。
        </div>
      </Card>

      <div v-if="market?.errors?.length" class="warn">
        部分子项降级：{{ market?.errors.join('；') }}
      </div>
      <div class="note">
        广度、情绪和板块指标按收盘日线计算。涨停按「封在该股合法限幅价上」判定：
        主板 10% / 主板 ST 5% / 创业板与科创板 20%（注册制下含 ST 仍 20%）/ 北交所 30%。
      </div>
    </template>
  </div>
</template>

<style scoped>
.mr-panel { display: flex; flex-direction: column; gap: var(--space-3); }
.hint { font-size: var(--text-xs); color: var(--color-text-muted); }
.note { font-size: var(--text-xs); color: var(--color-text-muted); line-height: 1.7; margin-top: 8px; }
.empty { text-align: center; color: var(--color-text-muted); padding: 18px 0; line-height: 1.8; font-size: var(--text-sm); }
.warn {
  font-size: var(--text-xs); color: #b7791f; background: #fefcbf;
  border-radius: var(--radius-md); padding: 6px 10px;
}
.up { color: #e74c3c; }
.down { color: #27ae60; }
.flat { color: var(--color-text-secondary); }
.muted { color: var(--color-text-muted); font-style: normal; }

.tone-row { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.tone-badge {
  display: inline-block; padding: 2px 12px; border-radius: var(--radius-full);
  color: #fff; font-size: var(--text-sm); font-weight: 600; white-space: nowrap;
}
.tone-reason { font-size: var(--text-sm); color: var(--color-text-secondary); line-height: 1.6; }

.idx-strip { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.idx-card {
  min-width: 104px; padding: 6px 10px; border: 1px solid var(--color-border);
  border-radius: var(--radius-md); background: var(--color-surface);
}
.idx-name { font-size: var(--text-xs); color: var(--color-text-muted); }
.idx-close { font-size: var(--text-md); font-weight: 600; font-variant-numeric: tabular-nums; }
.idx-chg { font-size: var(--text-xs); font-variant-numeric: tabular-nums; }

.stat-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
  gap: 6px 16px;
}
.stat { display: flex; justify-content: space-between; gap: 10px; font-size: var(--text-sm); }
.stat .k { color: var(--color-text-muted); white-space: nowrap; }
.stat .v { font-variant-numeric: tabular-nums; text-align: right; }
.stat .v i { font-size: var(--text-xs); }

.tab {
  font-family: inherit; font-size: var(--text-xs); padding: 2px 8px; margin-left: 4px;
  border: 1px solid var(--color-border); border-radius: var(--radius-sm);
  background: transparent; color: var(--color-text-secondary); cursor: pointer;
}
.tab.on { background: var(--color-primary); border-color: var(--color-primary); color: #fff; }

.tbl { width: 100%; border-collapse: collapse; font-size: var(--text-sm); }
/* 7 列表格在右栏展开时放不下 → 容器横向滚动，别让「成交额」被静默裁掉 */
.tbl-wrap { width: 100%; overflow-x: auto; }
.tbl-wrap .tbl { min-width: 460px; }
.tbl th {
  text-align: left; padding: 6px; border-bottom: 1px solid var(--color-border);
  color: var(--color-text-secondary); font-weight: 600; white-space: nowrap;
}
.tbl td { padding: 5px 6px; border-bottom: 1px solid var(--color-border-light); white-space: nowrap; }
.tbl .num { text-align: right; font-variant-numeric: tabular-nums; }
.tbl .name { font-weight: 600; }
.tbl .leader { color: var(--color-text-secondary); }
.tbl .empty { text-align: center; padding: 16px 0; }
/* 命中个股复盘行业的行：浅色底 + 左侧色条（Phase 2 联动，不改变表格结构） */
.tbl tr.hl { background: var(--color-primary-bg); }
.tbl tr.hl td:first-child { border-left: 3px solid var(--color-primary); padding-left: 5px; }
.narrative { font-size: var(--text-sm); line-height: 1.9; color: var(--color-text); margin: 0; white-space: pre-wrap; }
</style>
