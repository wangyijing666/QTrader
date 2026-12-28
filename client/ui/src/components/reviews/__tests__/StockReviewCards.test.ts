/**
 * StockReviewCards 测试（spec 61 Phase 2 前端：个股「日K × 分时」复盘卡片）
 *
 * 覆盖：正常渲染（pattern / 日K / 分时 / 支撑压力 / verdict）/ 六态徽标配色与风险态视觉区分 /
 * `stocks=null` 与 `items:[]` 两个空态不白屏 / `intraday="无分时数据"` 显示 — /
 * `daily={}` 不崩 / 红涨绿跌配色 / warnings 降级提示 / 未知 pattern 原样显示 / 行业高亮 prop。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import type { ReviewStockDay, ReviewStockItem } from '@/types'
import StockReviewCards from '../StockReviewCards.vue'

function item(over: Partial<ReviewStockItem> = {}): ReviewStockItem {
  return {
    trade_date: '2026-09-23',
    stock_code: '600756.SH',
    stock_name: '浪潮软件',
    industry: 'IT服务',
    daily: {
      close: 13.8, prev_close: 14.08, chg_pct: -1.99,
      ma5: 13.822, ma10: 13.794, ma20: 13.5, ma60: 14.3,
      ma_state: '缠绕', above_ma: ['ma20'],
      pos_60d: 40.9, win60_high: 15.2, win60_low: 11.97,
      vol_ratio: 1.1, volume_pattern: '常态', amplitude: 1.92,
      close_position: 11.1, gap_pct: -0.5,
    },
    intraday: {
      bars: 241, pre_close: 14.08, open: 14.05, close: 13.8, open_chg: -0.21,
      high: 14.06, high_time: '0930', low: 13.79, low_time: '1102',
      high_chg: -0.14, low_chg: -2.06, vwap: 13.827, close_vs_vwap: -0.2,
      tail_dir: -0.07, head_amt_ratio: 0.488, tail_amt_ratio: 0.31,
      path: '平开震荡', dense_zone: [13.8, 13.869],
    },
    levels: {
      support: [
        { price: 13.794, label: 'MA10' },
        { price: 13.79, label: '当日最低' },
      ],
      resistance: [{ price: 13.822, label: 'MA5' }],
      basis: '日K均线/60日极值 + 分时均价/成交密集区',
    },
    pattern: '缩量回调',
    pattern_reason: '缩量回调 → 多为洗盘，重点看下方支撑能否守住',
    plan_verdict: 'not_triggered',
    narrative: '',
    ...over,
  }
}

function day(over: Partial<ReviewStockDay> = {}): ReviewStockDay {
  return {
    date: '2026-09-23',
    items: [item()],
    by_pattern: { 缩量回调: 1 },
    warnings: [],
    ...over,
  }
}

/** 六态配色契约（语义配色，不是涨跌配色） */
const PATTERN_COLOR: Record<string, string> = {
  趋势健康: '#e74c3c',
  顶部预警: '#c0392b',
  派发嫌疑: '#d35400',
  超跌反弹: '#e67e22',
  缩量回调: '#7f8c8d',
  中性观望: '#95a5a6',
}

describe('StockReviewCards 个股日K×分时复盘卡片', () => {
  it('渲染头部：代码/名称/行业/pattern/pattern_reason/计划 verdict', () => {
    const w = mount(StockReviewCards, { props: { stocks: day() } })
    const text = w.text()
    expect(text).toContain('600756.SH')
    expect(text).toContain('浪潮软件')
    expect(text).toContain('IT服务')
    expect(text).toContain('缩量回调')
    expect(text).toContain('多为洗盘')
    expect(text).toContain('计划未触及')      // verdict 四态中文（not_triggered）
    expect(w.text()).toContain('共 1 只')
    w.unmount()
  })

  it('渲染日K一行（收盘/涨跌/均线排列/60日位置/量比形态/振幅/收盘位置/缺口）', () => {
    const w = mount(StockReviewCards, { props: { stocks: day() } })
    const line = w.findAll('.sr-line')[0].text()
    expect(line).toContain('13.80')
    expect(line).toContain('-1.99%')
    expect(line).toContain('缠绕')
    expect(line).toContain('站上 MA20')
    expect(line).toContain('40.9%')
    expect(line).toContain('常态')            // volume_pattern
    expect(line).toContain('1.92%')           // 振幅
    expect(line).toContain('11.1%')           // 收盘位置
    expect(line).toContain('-0.50%')          // 缺口
    w.unmount()
  })

  it('渲染分时一行（路径/开盘/高低点@时间/均价与收盘偏离/尾盘/量能分布）', () => {
    const w = mount(StockReviewCards, { props: { stocks: day() } })
    const line = w.findAll('.sr-line')[1].text()
    expect(line).toContain('平开震荡')
    expect(line).toContain('-0.21%')          // 开盘
    expect(line).toContain('14.06@0930')      // 最高 + 出现时间
    expect(line).toContain('13.79@1102')      // 最低 + 出现时间
    expect(line).toContain('13.83')           // VWAP
    expect(line).toContain('-0.20%')          // 收盘 vs 均价
    expect(line).toContain('-0.07%')          // 尾盘方向
    expect(line).toContain('49%')             // 早盘量能占比
    w.unmount()
  })

  it('标明旧日 K 的真实截止日和当日分时片段范围', () => {
    const stock = item({
      daily: { as_of: '2026-09-22' },
      intraday: { path: '分时覆盖不足', note: '覆盖 19/240 分钟，09:30 至 09:49' },
    })
    const wrapper = mount(StockReviewCards, { props: { stocks: day({ items: [stock] }) } })
    expect(wrapper.text()).toContain('最近日 K 截止 2026-09-22')
    expect(wrapper.text()).toContain('覆盖 19/240 分钟，09:30 至 09:49')
    expect(wrapper.text()).not.toContain('该日未取到分时')
    wrapper.unmount()
  })

  it('渲染支撑/压力（带来源标签，各最多 3 条）', () => {
    const it0 = item({
      levels: {
        support: [
          { price: 13.794, label: 'MA10' },
          { price: 13.79, label: '当日最低' },
          { price: 13.5, label: 'MA20' },
          { price: 11.97, label: '60日低' },   // 第 4 条应被截断（后端已限 3，前端再兜一层）
        ],
        resistance: [{ price: 13.822, label: 'MA5' }],
        basis: '日K均线 + 分时均价',
      },
    })
    const w = mount(StockReviewCards, { props: { stocks: day({ items: [it0] }) } })
    const line = w.findAll('.sr-line')[2].text()
    expect(line).toContain('MA10 13.79')
    expect(line).toContain('当日最低 13.79')
    expect(line).toContain('压力')
    expect(line).toContain('MA5 13.82')
    expect(line).not.toContain('60日低')
    expect(w.findAll('.lv')).toHaveLength(4)
    w.unmount()
  })

  it('六态 pattern 徽标各用对应语义色', () => {
    for (const [p, color] of Object.entries(PATTERN_COLOR)) {
      const w = mount(StockReviewCards, { props: { stocks: day({ items: [item({ pattern: p })] }) } })
      const badge = w.findAll('.badge')[0]
      expect(badge.text()).toBe(p)
      expect(badge.attributes('style')).toContain(color)
      w.unmount()
    }
  })

  it('风险态（顶部预警/派发嫌疑）与「趋势健康」视觉可区分', () => {
    const warn = mount(StockReviewCards, { props: { stocks: day({ items: [item({ pattern: '顶部预警' })] }) } })
    expect(warn.findAll('.badge')[0].classes()).toContain('pattern-warn')
    const warnColor = warn.findAll('.badge')[0].attributes('style')
    warn.unmount()

    const ok = mount(StockReviewCards, { props: { stocks: day({ items: [item({ pattern: '趋势健康' })] }) } })
    expect(ok.findAll('.badge')[0].classes()).not.toContain('pattern-warn')
    // 色值也必须不同：同色 + 有/无描边在截图里仍可能看混，故两重区分
    expect(ok.findAll('.badge')[0].attributes('style')).not.toBe(warnColor)
    ok.unmount()

    const dist = mount(StockReviewCards, { props: { stocks: day({ items: [item({ pattern: '派发嫌疑' })] }) } })
    expect(dist.findAll('.badge')[0].classes()).toContain('pattern-warn')
    dist.unmount()
  })

  it('计划 verdict 徽标按四态给中文与色值', () => {
    const cases: Record<string, [string, string]> = {
      triggered: ['计划触及', '#e67e22'],
      deviation: ['计划偏离', '#d35400'],
      not_triggered: ['计划未触及', '#7f8c8d'],
      no_data: ['计划无数据', '#95a5a6'],
    }
    for (const [v, [label, color]] of Object.entries(cases)) {
      const w = mount(StockReviewCards, { props: { stocks: day({ items: [item({ plan_verdict: v })] }) } })
      const badge = w.findAll('.badge')[1]
      expect(badge.text()).toBe(label)
      expect(badge.attributes('style')).toContain(color)
      w.unmount()
    }
  })

  it('涨跌配色：涨=up、跌=down、缺值=flat 且显示 —', () => {
    const w = mount(StockReviewCards, { props: { stocks: day() } })
    expect(w.find('.sr-line .down').exists()).toBe(true)     // chg_pct -1.99 → 绿
    w.unmount()

    const up = mount(StockReviewCards, {
      props: { stocks: day({ items: [item({ daily: { ...item().daily, chg_pct: 2.31, gap_pct: 0.4 } })] }) },
    })
    expect(up.find('.sr-line .up').exists()).toBe(true)
    expect(up.findAll('.sr-line')[0].text()).toContain('+2.31%')
    up.unmount()

    const nul = mount(StockReviewCards, {
      props: { stocks: day({ items: [item({ daily: { ...item().daily, chg_pct: undefined } })] }) },
    })
    expect(nul.findAll('.sr-line')[0].findAll('.flat').length).toBeGreaterThan(0)
    nul.unmount()
  })

  it('stocks 为 null：空态引导不白屏（提到 15:50 与「立即复盘」）', () => {
    const w = mount(StockReviewCards, { props: { stocks: null } })
    expect(w.find('.sr-empty').exists()).toBe(true)
    const text = w.text()
    expect(text).toContain('15:50')
    expect(text).toContain('立即复盘')
    expect(text).toContain('历史分时实测可回溯')     // 不再写"不可回补"（那是实测推翻的旧判断）
    expect(w.findAll('.sr-card')).toHaveLength(0)
    w.unmount()
  })

  it('items 为空数组：同样给空态引导', () => {
    const w = mount(StockReviewCards, { props: { stocks: day({ items: [], by_pattern: {} }) } })
    expect(w.find('.sr-empty').exists()).toBe(true)
    expect(w.text()).toContain('共 0 只')
    w.unmount()
  })

  it('intraday 为「无分时数据」（数值 null / dense_zone [null,null]）：显示 — 不崩', () => {
    const it0 = item({
      intraday: {
        path: '无分时数据',
        close_vs_vwap: null, tail_dir: null, open_chg: null,
        dense_zone: [null, null],
      },
    })
    const w = mount(StockReviewCards, { props: { stocks: day({ items: [it0] }) } })
    const line = w.findAll('.sr-line')[1].text()
    expect(line).toContain('无分时数据')
    expect(line).toContain('开盘 —')
    expect(line).toContain('最高 —')
    expect(line).toContain('最低 —')
    expect(line).toContain('收盘偏离 —')
    expect(line).toContain('尾盘 —')
    expect(line).not.toContain('0.00%')      // 关键：缺值不能退化成 0
    expect(w.text()).toContain('（该日未取到分时）')   // 行内给原因，别让用户以为是 bug
    w.unmount()
  })

  it('daily 为 {}（次新/停牌）：不崩且日K各格显示 —', () => {
    const w = mount(StockReviewCards, {
      props: { stocks: day({ items: [item({ daily: {}, pattern: '无日K数据' })] }) },
    })
    const line = w.findAll('.sr-line')[0].text()
    expect(line).toContain('收 ——')          // 收盘与涨跌幅两个 — 相邻（不得退化成 0）
    expect(line).toContain('均线 —')
    expect(line).toContain('60日位置 —%')
    expect(w.text()).toContain('无日K数据')
    w.unmount()
  })

  it('未知 pattern 原样显示（不吞文案）并用兜底色', () => {
    const w = mount(StockReviewCards, { props: { stocks: day({ items: [item({ pattern: '外星形态' })] }) } })
    const badge = w.findAll('.badge')[0]
    expect(badge.text()).toBe('外星形态')
    expect(badge.attributes('style')).toContain('#95a5a6')
    expect(badge.classes()).not.toContain('pattern-warn')
    w.unmount()
  })

  it('warnings 非空：出黄色降级提示条', () => {
    const w = mount(StockReviewCards, {
      props: { stocks: day({ warnings: ['600756.SH 分时末价与日K收盘不匹配（疑似取到别的交易日）→ 丢弃分时'] }) },
    })
    expect(w.find('.warn').text()).toContain('丢弃分时')
    expect(w.findAll('.sr-card')).toHaveLength(1)   // 降级不挡住已算出的部分
    w.unmount()
  })

  it('warnings 为空/缺失：不渲染提示条', () => {
    const w = mount(StockReviewCards, { props: { stocks: day({ warnings: [] }) } })
    expect(w.find('.warn').exists()).toBe(false)
    w.unmount()
  })

  it('highlightIndustry 命中时该卡加 hl 类，不命中/不传时无', () => {
    const hit = mount(StockReviewCards, { props: { stocks: day(), highlightIndustry: 'IT服务' } })
    expect(hit.find('.sr-card').classes()).toContain('hl')
    hit.unmount()

    const miss = mount(StockReviewCards, { props: { stocks: day(), highlightIndustry: '半导体' } })
    expect(miss.find('.sr-card').classes()).not.toContain('hl')
    miss.unmount()

    const none = mount(StockReviewCards, { props: { stocks: day() } })
    expect(none.find('.sr-card').classes()).not.toContain('hl')
    none.unmount()
  })

  it('narrative 有值才占位（空串不渲染），by_pattern 汇总在抬头', () => {
    const w = mount(StockReviewCards, {
      props: { stocks: day({ items: [item({ narrative: '今日缩量回踩 MA10，明日看 13.79 是否守住。' })],
                             by_pattern: { 缩量回调: 2, 趋势健康: 1 } }) },
    })
    expect(w.find('.sr-narrative').text()).toContain('13.79')
    expect(w.text()).toContain('缩量回调 2 · 趋势健康 1')
    w.unmount()

    const blank = mount(StockReviewCards, { props: { stocks: day() } })
    expect(blank.find('.sr-narrative').exists()).toBe(false)
    blank.unmount()
  })
})
