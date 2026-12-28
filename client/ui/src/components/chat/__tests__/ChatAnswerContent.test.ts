import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import type { ChatChart } from '@/types'
import ChatAnswerContent from '../ChatAnswerContent.vue'

vi.mock('markstream-vue', () => ({ default: { props: ['content'], template: '<p>{{ content }}</p>' } }))
vi.mock('../ChatAnswerChart.vue', () => ({
  __esModule: true, default: { props: ['chart'], template: '<figure>行情图表</figure>' },
}))

const chart: ChatChart = {
  type: 'bar', title: '涨跌幅对照', date: '2026-11-19', basis: '当日收盘相对开盘',
  unit: '%', labels: ['招商银行', '格力电器'], series: [{ name: '涨跌幅', values: [2, -1] }],
}

describe('聊天答复的图表位置', () => {
  it('无数据和纯文字答复都无需图表', () => {
    const wrapper = mount(ChatAnswerContent, { props: { content: '', chart: null } })
    expect(wrapper.find('figure').exists()).toBe(false)
    expect(wrapper.text()).toBe('')
  })

  it('先读结论，然后看图和剩余说明', async () => {
    const wrapper = mount(ChatAnswerContent, { props: { content: '两只股票走势分化。\n\n收盘以开盘为基准。', chart } })
    await flushPromises()
    expect(wrapper.findAll('p, figure').map(item => item.text())).toEqual([
      '两只股票走势分化。', '行情图表', '收盘以开盘为基准。',
    ])
  })
})

const outlook = [
  '**投资建议** 等待下次收盘再评估。',
  '目前不能确认走势将延续：只有一个交易日的收盘，缺少同期基准。',
  '**观察时点** 下一交易日收盘后',
  '- **延续条件** 收盘回升且上涨家数增多。\n- **转弱信号** 收盘走低且下跌家数增多。',
  '成交及成分股详情见[行情原文](https://example.com/market)。',
].join('\n\n')

describe('分析答复的阅读视图', () => {
  it('在折叠状态复制原始全文并显示结果', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    try {
      const content = '当天偏弱。\n\n分项数据与原始引用。'
      const wrapper = mount(ChatAnswerContent, { props: { content, presentation: {
        version: 1, excerpts: [{ task_id: 1, role: 'lead', text: '当天偏弱。' }],
      } } })
      await wrapper.get('button[aria-label="复制完整回答"]').trigger('click')
      await flushPromises()
      expect(writeText).toHaveBeenCalledWith(content)
      expect(wrapper.get('[role="status"]').text()).toBe('已复制')
      expect(wrapper.get<HTMLDetailsElement>('details').element.open).toBe(false)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('新答复首屏显示核验段落、缺口和图表，展开查看细节', async () => {
    const lead = '两项走势分化。'
    const extra = '这里是逐日数字。'
    const gap = '第二项缺少同期基准。'
    const content = [lead, extra, gap].join('\n\n')
    const wrapper = mount(ChatAnswerContent, { props: { content, chart, presentation: {
      version: 1, excerpts: [{ task_id: 1, role: 'lead', text: lead }, { task_id: 2, role: 'gap', text: gap }],
    } } })
    await flushPromises()
    const preview = wrapper.get('.answer-preview')
    expect(preview.text()).toContain(gap)
    expect(preview.text()).not.toContain(extra)
    const details = wrapper.get<HTMLDetailsElement>('details')
    expect(details.element.open).toBe(false)
    expect(wrapper.get('figure').element.closest('details')).toBeNull()
    details.get('summary').element.click()
    expect(details.element.open).toBe(true)
    expect(details.text()).toContain(extra)
    expect(wrapper.find('figure').exists()).toBe(true)
  })

  it('旧答复先展示实际走势判断、依据和观察条件，展开可读取未改写的全文', () => {
    const wrapper = mount(ChatAnswerContent, { props: { content: outlook } })
    const preview = wrapper.get('.answer-preview')
    expect(preview.get('h3').text()).toBe('目前不能确认走势将延续')
    expect(preview.text()).toContain('缺少同期基准')
    expect(preview.findAll('dt').map(node => node.text())).toEqual(['延续条件', '转弱信号'])
    expect(preview.text()).toContain('下一交易日收盘后')
    expect(preview.text()).not.toContain('投资建议')
    const details = wrapper.get<HTMLDetailsElement>('details')
    expect(details.element.open).toBe(false)
    details.get('summary').element.click()
    expect(details.element.open).toBe(true)
    expect(details.get('p').text()).toBe(outlook)
    details.get('summary').element.click()
    expect(details.element.open).toBe(false)
  })

  it('普通长篇单项分析保留开头原文，短答、复合任务及未回答的问题直接显示全文', () => {
    const first = '两项指标方向一致。'
    const content = first + '\n\n' + '这段是已经核实的数据及其适用范围。'.repeat(30)
    const props = { content, outcomes: [{ kind: 'analysis', status: 'completed' }] }
    const wrapper = mount(ChatAnswerContent, { props })
    expect(wrapper.get('.answer-preview').text()).toContain(first)
    for (const outcomes of [[...props.outcomes, { kind: 'quote', status: 'completed' }], [{ kind: 'analysis', status: 'no_data' }]]) {
      expect(mount(ChatAnswerContent, { props: { content, outcomes } }).find('details').exists()).toBe(false)
    }
    expect(mount(ChatAnswerContent, { props: { ...props, content: first } }).find('details').exists()).toBe(false)
  })

  it('代码里的观察标签、缺项的观察清单及图表保持原有阅读顺序', async () => {
    for (const content of ['```markdown\n' + outlook + '\n```', outlook.replace('**转弱信号**', '**其他**')]) {
      expect(mount(ChatAnswerContent, { props: { content } }).find('details').exists()).toBe(false)
    }
    const wrapper = mount(ChatAnswerContent, { props: { content: outlook, chart } })
    await flushPromises()
    expect(wrapper.find('figure').exists()).toBe(true)
    expect(wrapper.find('details').exists()).toBe(false)
  })
})
