import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import LatencyCard from '../LatencyCard.vue'
import type { MetricQuantiles } from '@/api/metrics'

function data(over: Partial<MetricQuantiles> = {}): MetricQuantiles {
  return {
    metric: 'tool',
    metric_name: 'qtrader_tool_execution_duration_seconds',
    window: '1h',
    window_semantics: 'rolling_window',
    since: '2026-10-20 21:00:00',
    since_ts: 1792501200,
    unit: 'seconds',
    buckets: [0.1, 0.5, 1, 5, 10, 30, 60],
    group_label: 'tool_name',
    groups_by: 'tool_name',
    samples: 12,
    count: 12,
    sum: 3.7,
    p50: 0.09,
    p90: 1.24,
    p95: 3.02,
    p99: 3.2,
    capped: false,
    low_sample: false,
    min_samples_recommended: { p50: 5, p90: 20, p95: 20, p99: 100 },
    groups: [
      {
        group_key: 'get_market_quote',
        group_label: 'tool_name',
        samples: 12,
        count: 12,
        sum: 3.7,
        p50: 0.09,
        p90: 1.24,
        p95: 3.02,
        p99: 3.2,
        capped: false,
        low_sample: false,
        note: null,
      },
    ],
    note: null,
    ...over,
  }
}

function mountCard(over: Partial<MetricQuantiles> = {}) {
  return mount(LatencyCard, {
    props: {
      metric: 'tool',
      title: '工具执行耗时（P95）',
      description: '约 95% 的单次工具调用在此时长内完成。',
      data: data(over),
    },
  })
}

describe('LatencyCard', () => {
  it('渲染 P95 主值、四个分位、样本与分组表', () => {
    const wrapper = mountCard()
    expect(wrapper.find('.stat-card-value').text()).toContain('3.020')
    expect(wrapper.findAll('.quantile-value').map(n => n.text())).toEqual([
      '0.090', '1.240', '3.020', '3.200',
    ])
    expect(wrapper.text()).toContain('样本数 12')
    const table = wrapper.get('.data-table')
    expect(wrapper.get('.stat-card-description').text()).toContain('95% 的单次工具调用')
    expect(wrapper.get('.stat-card-unit').text()).toBe('秒')
    expect(wrapper.text()).not.toContain('qtrader_tool')
    expect(table.findAll('thead th').map(header => header.text())).toEqual(['工具', '样本数', 'P95（秒）', '超出上限'])
    const tool = table.get('tbody td')
    expect(tool.text()).toContain('实时行情')
    expect(tool.text()).toContain('涨跌幅、成交量和盘口')
    expect(tool.get('code').text()).toBe('get_market_quote')
    wrapper.unmount()
  })

  it('空数据渲染 -- 与「无样本」，不出现 NaN/undefined', () => {
    const wrapper = mountCard({
      samples: 0, count: 0, sum: 0, p50: null, p90: null, p95: null, p99: null,
      groups: [], note: '无样本',
    })
    const text = wrapper.text()
    expect(text).toContain('--')
    expect(text).toContain('无样本')
    expect(text).not.toContain('NaN')
    expect(text).not.toContain('undefined')
    wrapper.unmount()
  })

  it('样本不足与触顶提示直接说明数量和秒数', () => {
    const wrapper = mountCard({ samples: 3, low_sample: true, capped: true, p95: 60 })
    const alerts = wrapper.findAll('.alert-warn').map(n => n.text())
    expect(alerts).toContain('样本不足（3 个，至少需 20 个），分位仅供参考')
    expect(alerts).toContain('P95 已超过统计上限（60 秒），实际耗时更长')
    wrapper.unmount()
  })

  it('窗口截断时显示不完整提示', () => {
    const wrapper = mountCard({ truncated: true })
    expect(wrapper.text()).toContain('窗口数据不完整')
    wrapper.unmount()
  })
})
