/**
 * 响应式修复守卫测试（P2-5）
 *
 * 背景：全项目此前 0 个 `@media`，且 `html,body{overflow:hidden}` + `.app-shell{overflow:hidden}`
 * 叠加硬 `min-width`（BacktestPanel `.bt-quote-card: min-width:360px` 且父容器无 flex-wrap、
 * SentimentSection `.sector-sentiment: width:270px;flex-shrink:0`）→ 1366px 屏开 AI 面板后
 * 内容被裁切且无滚动条。
 *
 * 本测试直接对源码断言关键声明（happy-dom 不应用 SFC scoped 样式，故用静态断言锁住）：
 *   1. `.bt-cards-row` 允许换行，`.bt-quote-card` 去掉硬 min-width
 *   2. 存在 `@media (max-width: 1440px)` 断点收窄 AI 面板 / 板块情绪列
 *   3. `.main-content` 在内容过宽时提供滚动条（不再静默裁切）
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const srcDir = resolve(here, '..', '..')
const read = (p: string) => readFileSync(join(srcDir, p), 'utf-8')

/** 取出某选择器的声明块（同一行或跨行均可） */
function rule(css: string, selector: string): string {
  const idx = css.indexOf(selector)
  expect(idx, `未找到选择器 ${selector}`).toBeGreaterThan(-1)
  const open = css.indexOf('{', idx)
  const close = css.indexOf('}', open)
  return css.slice(open + 1, close)
}

describe('响应式：回测页工具条不再硬撑宽度（2026-10-07 布局改版：两卡并排 → 单行工具条+参数抽屉）', () => {
  const src = read('pages/strategy/BacktestPanel.vue')

  it('.bt-toolbar 允许 flex-wrap: wrap（窄屏工具条换行不裁切）', () => {
    expect(rule(src, '.bt-toolbar {')).toMatch(/flex-wrap:\s*wrap/)
  })

  it('旧两卡布局类已随改版移除（不再有硬 min-width 源头）', () => {
    expect(src).not.toMatch(/\.bt-cards-row|\.bt-quote-card|\.bt-params-card/)
  })

  it('存在 @media (max-width: 1024px) 断点（窄屏取消 sticky 回常规流）', () => {
    expect(src).toMatch(/@media\s*\(max-width:\s*1024px\)/)
  })

  it('.bt-toolbar sticky 让出策略页 tab 行高度（top: 36px，堆叠不互相遮挡）', () => {
    expect(rule(src, '.bt-toolbar {')).toMatch(/top:\s*36px/)
  })
})

describe('响应式：策略页 tab 行 sticky 置顶（滚动时"策略说明/回测/代码/选股"始终可见）', () => {
  it('.tab-bar position: sticky + 不透明背景（内容从下滚过不透字）', () => {
    const src = read('pages/StrategyPage.vue')
    const body = rule(src, '.tab-bar {')
    expect(body).toMatch(/position:\s*sticky/)
    expect(body).toMatch(/background:\s*#fff/)
    expect(body).toMatch(/z-index/)
  })
})

describe('响应式：AI 面板与行情卡片', () => {
  it('市场情绪卡片按容器宽度切换为纵向布局，取消板块固定宽度', () => {
    const src = read('pages/market/SentimentSection.vue')
    const narrow = src.slice(src.indexOf('@container (max-width: 860px)'))
    expect(rule(narrow, '.sentiment-body')).toMatch(/flex-direction:\s*column/)
    expect(rule(narrow, '.sector-sentiment')).toMatch(/width:\s*auto/)
  })
})

describe('响应式：内容过宽时不再静默裁切', () => {
  it('.main-content 提供横向滚动', () => {
    const src = read('components/layout/AppLayout.vue')
    expect(rule(src, '.main-content {')).toMatch(/overflow-x:\s*auto/)
    expect(src).toMatch(/<main class="main-content" aria-label="主内容">/)
  })

  it('.main-area / .main 保持 min-width: 0（可收缩，不被内容撑破）', () => {
    const src = read('components/layout/AppLayout.vue')
    expect(rule(src, '.main-area {')).toMatch(/min-width:\s*0/)
    expect(rule(src, '.main {')).toMatch(/min-width:\s*0/)
  })
})
