/**
 * KnowledgePage 组件测试（spec 89 §2.7）
 *
 * 契约要求四态渲染都不能是空白：`loading` / 空结果 / `abstain` / 错误。
 * 另外锁住两条容易被忽略的：
 *   1. **空 query 不发请求**（否则必然吃一个 400 并在控制台报错）
 *   2. 引用展开要能看到 `chunk_id` 与 `source` 全字段（引用溯源的验收点）
 * 以及空数据边界：`data` 为 `null`、`items` 缺失、`trace` 缺失都不得崩、
 * 不得渲染出 `NaN` / `undefined` 字面量。
 *
 * 命名必须是 `*.test.ts`（vitest.config.ts 的 include 只收 `*.test.ts`；
 * 写成 `.spec.ts` 会静默不执行 = 假绿）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  searchKb: vi.fn(),
  reindexKb: vi.fn(),
  getKbStats: vi.fn(),
  opStart: vi.fn(),
  opComplete: vi.fn(),
  opFail: vi.fn(),
  opUpdateProgress: vi.fn(),
}))

vi.mock('@/api/kb', () => ({
  searchKb: mocks.searchKb,
  reindexKb: mocks.reindexKb,
  getKbStats: mocks.getKbStats,
}))

vi.mock('@/stores/operation', () => ({
  useOperationStore: () => ({
    start: mocks.opStart,
    complete: mocks.opComplete,
    fail: mocks.opFail,
    updateProgress: mocks.opUpdateProgress,
  }),
}))

import KnowledgePage from '../KnowledgePage.vue'

const TRACE = {
  bm25_n: 12, vector_n: 8, fused_n: 15, reranked_n: 2,
  provider: 'dashscope', reranker: 'dashscope', bm25_mode: 'fulltext',
  embedding_degraded: false,
}

function item(over: Record<string, unknown> = {}) {
  return {
    chunk_id: 101,
    text: '公司发布2026年半年度报告，营业收入同比增长。',
    score: 0.0321,
    rerank_score: 0.9,
    breadcrumb: '上半年业绩 > 分产品收入',
    source: {
      type: 'report', stock_code: '600519.SH', title: '贵州茅台2026Q2点评',
      url: 'https://data.eastmoney.com/report/info/AP1.html',
      published_at: '2026-08-28',
    },
    ...over,
  }
}

function answer(items = [item()]) {
  return { code: 200, data: { ok: true, verdict: 'answer', items, trace: TRACE } }
}

function stats(over: Record<string, unknown> = {}) {
  return { code: 200, data: { docs: 621, chunks: 1453, embedded: 1453, last_run: null, ...over } }
}

async function mountPage() {
  const wrapper = mount(KnowledgePage)
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  mocks.searchKb.mockReset()
  mocks.reindexKb.mockReset()
  mocks.getKbStats.mockReset()
  mocks.opStart.mockReset()
  mocks.opComplete.mockReset()
  mocks.opFail.mockReset()
  mocks.opUpdateProgress.mockReset()
  mocks.getKbStats.mockResolvedValue(stats())
  mocks.opStart.mockReturnValue('op-1')
})

describe('KnowledgePage', () => {
  it('渲染不报错，且默认显示引导文案（不是空白）', async () => {
    const wrapper = await mountPage()
    expect(wrapper.find('[data-test="kb-idle"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="kb-query"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="kb-search-btn"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('空 query 不发请求，并提示（避免必然的 400）', async () => {
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(mocks.searchKb).not.toHaveBeenCalled()
    expect(wrapper.find('[data-test="kb-error"]').text()).toContain('请输入检索问题')
    wrapper.unmount()
  })

  it('检索成功渲染片段：来源徽标 / 正文 / 原文链接 / breadcrumb / 分数', async () => {
    mocks.searchKb.mockResolvedValue(answer())
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('茅台营收')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()

    const items = wrapper.findAll('[data-test="kb-item"]')
    expect(items.length).toBe(1)
    expect(wrapper.find('[data-test="kb-source-type"]').text()).toBe('研报')
    expect(wrapper.find('[data-test="kb-text"]').text()).toContain('营业收入同比增长')
    expect(wrapper.find('[data-test="kb-breadcrumb"]').text()).toBe('上半年业绩 > 分产品收入')

    const link = wrapper.find('[data-test="kb-url"]')
    expect(link.attributes('href')).toBe('https://data.eastmoney.com/report/info/AP1.html')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener')
    expect(wrapper.text()).toContain('0.0321')
    wrapper.unmount()
  })

  it('传参正确（query 去空白 + top_k + stock_code + date_from）', async () => {
    mocks.searchKb.mockResolvedValue(answer())
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('  茅台营收  ')
    await wrapper.find('[data-test="kb-stock"]').setValue('600519.SH')
    await wrapper.find('[data-test="kb-date"]').setValue('2026-01-01')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(mocks.searchKb).toHaveBeenCalledWith({
      query: '茅台营收', top_k: 5, stock_code: '600519.SH', date_from: '2026-01-01',
    })
    wrapper.unmount()
  })

  it('trace 八个字段都渲染出来（面试可解释性）', async () => {
    mocks.searchKb.mockResolvedValue(answer())
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('茅台')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    const txt = wrapper.find('[data-test="kb-trace"]').text()
    for (const frag of ['BM25 12', '向量 8', '融合 15', '重排 2',
                        'provider=dashscope', 'reranker=dashscope', 'bm25=fulltext']) {
      expect(txt).toContain(frag)
    }
    wrapper.unmount()
  })

  it('abstain 显示「未找到依据」卡片而不是空白', async () => {
    mocks.searchKb.mockResolvedValue({ code: 200, data: {
      ok: true, verdict: 'abstain', items: [], trace: TRACE,
      note: '未找到足够依据，拒绝作答', reason: 'empty_results', best_score: null,
    } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('完全无关的问题')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    const card = wrapper.find('[data-test="kb-abstain"]')
    expect(card.exists()).toBe(true)
    expect(wrapper.find('[data-test="kb-abstain-title"]').text()).toBe('未找到依据')
    // note 必须**原样**显示（后端固定常量，前端不许润色）
    expect(wrapper.find('[data-test="kb-abstain-note"]').text())
      .toBe('未找到足够依据，拒绝作答')
    expect(card.text()).toContain('语料里没有命中')
    expect(wrapper.findAll('[data-test="kb-item"]').length).toBe(0)
    // 拒答态不得出现错误态元素（两者视觉/语义必须可区分）
    expect(wrapper.find('[data-test="kb-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('拒答态提示已放宽检索的轮数（依据 trace.abstain）', async () => {
    mocks.searchKb.mockResolvedValue({ code: 200, data: {
      ok: true, verdict: 'abstain', items: [], relaxed: true,
      trace: { ...TRACE, abstain: { t_low: 0.96, t_floor: 0.95, relax_rounds_used: 1,
        attempts: [{ strategy: 'strip_stopwords+lower_threshold', query: '光库科技 营收',
          min_score: 0.86, top1: 0.91 }] } },
      note: '未找到足够依据，拒绝作答', reason: 'below_low', best_score: 0.91,
    } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('光库科技营收')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-abstain-relax"]').text()).toContain('已尝试放宽检索 1 轮')
    expect(wrapper.find('[data-test="kb-abstain-reason"]').text())
      .toContain('相关度过低（放宽重检后仍未达标）')
    wrapper.unmount()
  })

  it('低分拒答显示「相关度过低」', async () => {
    mocks.searchKb.mockResolvedValue({ code: 200, data: {
      ok: true, verdict: 'abstain', items: [], trace: TRACE, reason: 'below_low',
    } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('x')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-abstain"]').text()).toContain('相关度过低')
    wrapper.unmount()
  })

  it('链路故障（ok=false）走错误态，与拒答态可区分', async () => {
    mocks.searchKb.mockResolvedValue({ code: 200, data: {
      ok: false, error: 'embedding 不可用: 端点 500', items: [], trace: TRACE,
    } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('茅台营收')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-error"]').text()).toContain('embedding 不可用')
    expect(wrapper.find('[data-test="kb-abstain"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('items 为 undefined / null 时不崩，且不影响四态判定', async () => {
    for (const items of [undefined, null, []]) {
      mocks.searchKb.mockResolvedValue({ code: 200, data: {
        ok: true, verdict: 'abstain', items, trace: TRACE, reason: 'empty_results',
      } })
      const wrapper = await mountPage()
      await wrapper.find('[data-test="kb-query"]').setValue('q')
      await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-test="kb-abstain"]').exists()).toBe(true)
      expect(wrapper.findAll('[data-test="kb-item"]').length).toBe(0)
      wrapper.unmount()
    }
  })

  it('answer 但零命中显示「没有检索到相关片段」', async () => {
    mocks.searchKb.mockResolvedValue(answer([]))
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('x')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-empty"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('接口报错显示错误文案，页面不崩', async () => {
    mocks.searchKb.mockRejectedValue({ response: { data: { msg: '检索失败：超时' } } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('x')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-error"]').text()).toContain('检索失败：超时')
    wrapper.unmount()
  })

  it('展开引用能看到 chunk_id 与 source 全字段', async () => {
    mocks.searchKb.mockResolvedValue(answer())
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('茅台')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-cite"]').exists()).toBe(false)
    await wrapper.find('[data-test="kb-expand"]').trigger('click')
    const cite = wrapper.find('[data-test="kb-cite"]')
    expect(cite.exists()).toBe(true)
    const txt = cite.text()
    expect(txt).toContain('101')
    expect(txt).toContain('600519.SH')
    expect(txt).toContain('贵州茅台2026Q2点评')
    expect(txt).toContain('2026-08-28')
    wrapper.unmount()
  })

  it('统计为空 / last_run 为 null 时不崩，显示「尚无索引记录」', async () => {
    mocks.getKbStats.mockResolvedValue({ code: 200, data: null })
    const wrapper = await mountPage()
    expect(wrapper.find('[data-test="kb-last-run-empty"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('NaN')
    expect(wrapper.text()).not.toContain('undefined')
    wrapper.unmount()
  })

  it('有 last_run 时显示状态与条数', async () => {
    mocks.getKbStats.mockResolvedValue(stats({ last_run: {
      run_id: 4, status: 'finished', started_at: '2026-10-17 12:00:00',
      finished_at: '2026-10-17 12:01:00', docs: 295, chunks: 714,
      embedded: 714, skipped: 326, note: '',
    } }))
    const wrapper = await mountPage()
    const el = wrapper.find('[data-test="kb-last-run"]')
    expect(el.exists()).toBe(true)
    expect(el.text()).toContain('finished')
    wrapper.unmount()
  })

  it('检索结果 data 为 null / trace 缺失时不崩', async () => {
    mocks.searchKb.mockResolvedValue({ code: 200, data: null })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('x')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-trace"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('NaN')
    wrapper.unmount()
  })

  it('降级时提示「已降级为纯关键词」', async () => {
    mocks.searchKb.mockResolvedValue({ code: 200, data: {
      ok: true, verdict: 'answer', items: [item()],
      trace: { ...TRACE, provider: 'keywords_fallback', embedding_degraded: true },
    } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-query"]').setValue('茅台')
    await wrapper.find('[data-test="kb-search-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="kb-trace"]').text()).toContain('已降级为纯关键词')
    wrapper.unmount()
  })

  it('重建索引：调用接口并驱动操作条', async () => {
    mocks.reindexKb.mockResolvedValue({ code: 200, data: { run_id: 99 } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-reindex"]').trigger('click')
    await flushPromises()
    expect(mocks.reindexKb).toHaveBeenCalled()
    expect(mocks.opStart).toHaveBeenCalled()
    expect(mocks.opUpdateProgress).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('重建索引遇 409 时如实提示「已有索引任务在运行」', async () => {
    mocks.reindexKb.mockRejectedValue({ response: { status: 409,
                                                     data: { msg: '已有索引任务在运行' } } })
    const wrapper = await mountPage()
    await wrapper.find('[data-test="kb-reindex"]').trigger('click')
    await flushPromises()
    expect(mocks.opFail).toHaveBeenCalled()
    expect(wrapper.find('[data-test="kb-error"]').text()).toContain('已有索引任务在运行')
    wrapper.unmount()
  })
})
