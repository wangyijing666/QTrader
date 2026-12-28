/**
 * MarketReviewPanel 测试（spec 61 Phase 1 前端）
 *
 * 覆盖：定调徽标与理由 / 指数卡片（含"无前收 → —"边界）/ 广度与情绪数字 /
 * 板块 top↔bottom 切换与行渲染 / 无数据空态不白屏 / 无叙述不占位 /
 * 子项降级提示 / 口径标注存在。
 */
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import type { MarketReview } from '@/types'
import MarketReviewPanel from '../MarketReviewPanel.vue'

function market(over: Partial<MarketReview> = {}): MarketReview {
  return {
    date: '2026-09-23',
    indices: [
      { code: '000001.SH', name: '上证指数', open: 3240, high: 3260, low: 3220,
        close: 3237.5, volume: 1, amount: 1, change_pct: -0.39, source: 'tdx' },
      { code: '399006.SZ', name: '创业板指', open: 2100, high: 2120, low: 2080,
        close: 2110.2, volume: 1, amount: 1, change_pct: 0.52 },
    ],
    breadth: {
      date: '2026-09-23', total: 6869, excluded: 20, up: 1931, down: 4265, flat: 673,
      up_ratio: 0.2811, gt5: 205, lt_minus5: 132, limit_up: 51, limit_down: 20,
      median_chg: -0.607, equal_weight_chg: -0.4, amount_total: 2231889000000,
      amount_ma5: 2453700000000, amount_ratio: 0.91,
    },
    sentiment: {
      date: '2026-09-23', limit_up: 51, limit_down: 20, broken: 42, max_streak: 4,
      max_streak_code: '000910.SZ', prev_limit_up: 64, trend: 'down',
    },
    sectors: {
      date: '2026-09-23', n_industries: 129,
      top: [
        { industry: '非金属材料Ⅱ', n: 8, chg: 2.598, up_ratio: 1, momentum_5d: 1.2,
          leader_code: '600176.SH', leader_name: '中国巨石', leader_chg: 4.4, amount: 1e9 },
        { industry: '半导体', n: 178, chg: 1.409, up_ratio: 0.98, momentum_5d: 2.1,
          leader_code: '688981.SH', leader_name: '中芯国际', leader_chg: 4.4, amount: 2e9 },
      ],
      bottom: [
        { industry: '煤炭', n: 34, chg: -5.09, up_ratio: 0.03, momentum_5d: -3.3,
          leader_code: '601088.SH', leader_name: '中国神华', leader_chg: -1.2, amount: 5e8 },
      ],
    },
    tone: '普跌',
    tone_reason: '上涨家数占比 28%、中位数 -0.61%，跌停 20 家，普遍承压',
    narrative: '今天是普跌格局，成交额只有 5 日均量的 0.91 倍。',
    errors: [],
    ...over,
  }
}

describe('MarketReviewPanel', () => {
  it('渲染定调徽标与理由', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    expect(w.find('.tone-badge').text()).toBe('普跌')
    expect(w.find('.tone-reason').text()).toContain('28%')
    w.unmount()
  })

  it('渲染指数卡片且红涨绿跌', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    const cards = w.findAll('.idx-card')
    expect(cards).toHaveLength(2)
    expect(cards[0].text()).toContain('上证指数')
    expect(cards[0].text()).toContain('通达信日线')
    expect(cards[1].text()).toContain('历史归档')
    expect(cards[0].find('.idx-chg').classes()).toContain('down')
    expect(cards[1].find('.idx-chg').classes()).toContain('up')
    w.unmount()
  })

  it('指数缺前收（change_pct=null）显示 — 而不是 0.00%', () => {
    const m = market()
    m.indices[0].change_pct = null
    const w = mount(MarketReviewPanel, { props: { market: m } })
    expect(w.findAll('.idx-card')[0].find('.idx-chg').text()).toBe('—')
    w.unmount()
  })

  it('渲染广度与情绪数字', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    const text = w.text()
    expect(text).toContain('1931')
    expect(text).toContain('4265')
    expect(text).toContain('28%')          // up_ratio 百分化
    expect(text).toContain('-0.61%')       // 中位数
    expect(text).toContain('22319 亿')     // 成交额亿元
    expect(text).toContain('0.91')         // 量能比
    expect(text).toContain('000910.SZ')    // 最高连板股
    expect(text).toContain('降温')          // 昨日涨停 64 → 今日 51
    w.unmount()
  })

  it('板块默认前 10，可切到跌幅榜', async () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    expect(w.findAll('tbody tr')).toHaveLength(2)
    expect(w.text()).toContain('非金属材料Ⅱ')
    await w.findAll('.tab')[1].trigger('click')
    expect(w.findAll('tbody tr')).toHaveLength(1)
    expect(w.text()).toContain('煤炭')
    w.unmount()
  })

  it('板块行含上涨占比/5日动量/龙头/成交额', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    const row = w.findAll('tbody tr')[0].text()
    expect(row).toContain('+2.60%')
    expect(row).toContain('100%')
    expect(row).toContain('+1.20%')
    expect(row).toContain('中国巨石')
    expect(w.text()).toContain('共 129 个行业')
    w.unmount()
  })

  it('有叙述时渲染，并提示以上表为准', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    expect(w.find('.narrative').text()).toContain('普跌格局')
    expect(w.text()).toContain('以上表为准')
    w.unmount()
  })

  it('无叙述时不渲染叙述卡片（不留空白块）', () => {
    const w = mount(MarketReviewPanel, { props: { market: market({ narrative: '' }) } })
    expect(w.find('.narrative').exists()).toBe(false)
    w.unmount()
  })

  it('无数据（date=null）显示空态引导，不白屏', () => {
    const w = mount(MarketReviewPanel, {
      props: {
        market: {
          date: null, indices: [], breadth: {}, sentiment: {}, sectors: {},
          tone: '', tone_reason: '', narrative: '',
        },
      },
    })
    expect(w.text()).toContain('还没有大盘/板块复盘')
    expect(w.find('.tone-badge').exists()).toBe(false)
    w.unmount()
  })

  it('market 为 null 不崩溃', () => {
    const w = mount(MarketReviewPanel, { props: { market: null } })
    expect(w.text()).toContain('还没有大盘/板块复盘')
    w.unmount()
  })

  it('子项降级时给出提示，且仍渲染已算出的部分', () => {
    const w = mount(MarketReviewPanel, {
      props: { market: market({ errors: ['sectors:db down'] }) },
    })
    expect(w.find('.warn').text()).toContain('sectors:db down')
    expect(w.find('.tone-badge').exists()).toBe(true)
    w.unmount()
  })

  it('渲染日终时点与各市场限幅档位', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    const text = w.text()
    // 限幅档位（修正后：ST 5% 只对主板；创业板/科创板含 ST 仍 20%）
    expect(text).toContain('主板 ST 5%')
    expect(text).toContain('创业板与科创板 20%')
    expect(text).toContain('北交所 30%')
    expect(text).toContain('含 ST 仍 20%')
    // 时点声明
    expect(text).toContain('收盘日线')
    expect(text).toContain('日终规则判定')
    w.unmount()
  })

  // ── Phase 2 联动：个股复盘的行业 → 板块榜高亮 ────────────────

  it('highlightIndustries 命中的行业行加 hl 类（浅底+色条），未命中不加', () => {
    const w = mount(MarketReviewPanel, {
      props: { market: market(), highlightIndustries: ['半导体'] },
    })
    const rows = w.findAll('tbody tr')
    expect(rows[0].text()).toContain('非金属材料Ⅱ')
    expect(rows[0].classes()).not.toContain('hl')
    expect(rows[1].text()).toContain('半导体')
    expect(rows[1].classes()).toContain('hl')
    w.unmount()
  })

  it('不传 highlightIndustries 时行为与 Phase 1 一致（无任何高亮行）', () => {
    const w = mount(MarketReviewPanel, { props: { market: market() } })
    expect(w.findAll('tbody tr.hl')).toHaveLength(0)
    w.unmount()

    // 传空数组同样不高亮（页面在个股层为空时会传 []）
    const empty = mount(MarketReviewPanel, { props: { market: market(), highlightIndustries: [] } })
    expect(empty.findAll('tbody tr.hl')).toHaveLength(0)
    empty.unmount()
  })

  it('跌幅榜切换后依然按行业命中高亮', async () => {
    const w = mount(MarketReviewPanel, {
      props: { market: market(), highlightIndustries: ['煤炭'] },
    })
    await w.findAll('.tab')[1].trigger('click')
    const rows = w.findAll('tbody tr')
    expect(rows).toHaveLength(1)
    expect(rows[0].classes()).toContain('hl')
    w.unmount()
  })
})
