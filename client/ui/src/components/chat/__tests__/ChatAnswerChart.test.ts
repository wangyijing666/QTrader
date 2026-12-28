import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ChatChart } from '@/types'
import ChatAnswerChart from '../ChatAnswerChart.vue'

const plot = vi.hoisted(() => ({
  init: vi.fn(),
  setOption: vi.fn(),
  getDom: vi.fn(),
  on: vi.fn(),
  dispatchAction: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
}))
vi.mock('echarts', () => ({ init: plot.init }))

const chart: ChatChart = {
  type: 'line', title: '分时走势对照', date: '2026-11-19', basis: '各自 09:50 分钟末价为基准',
  unit: '%', labels: ['09:50', '09:51', '09:52'],
  series: [{ name: '招商银行', values: [0, null, -4.1], prices: [40, null, 38.36], price_unit: '元' }],
}

describe('对话图表', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    plot.init.mockReturnValue(plot)
  })

  it('数据为空时没有图表', () => {
    const wrapper = mount(ChatAnswerChart, { props: { chart: null } })
    expect(wrapper.find('figure').exists()).toBe(false)
    expect(plot.init).not.toHaveBeenCalled()
  })

  it('按所选时刻读取精确值，空点不连成曲线', async () => {
    const wrapper = mount(ChatAnswerChart, { props: { chart } })
    await nextTick()
    expect(wrapper.get('figcaption').text()).toContain('各自 09:50 分钟末价为基准')
    expect(wrapper.text()).toContain('-4.10%')
    expect(wrapper.text()).toContain('38.36 元')
    expect(plot.setOption.mock.calls[0][0].series[0]).toMatchObject({ connectNulls: false, data: [0, null, -4.1] })
    expect(plot.setOption.mock.calls[0][0].tooltip.triggerOn).toBe('mousemove|click|mousewheel')
    await wrapper.get('select').setValue('1')
    expect(wrapper.text()).toContain('暂无数据')
    await wrapper.get('select').setValue('0')
    expect(wrapper.text()).toContain('0.00%')
    expect(plot.dispatchAction).toHaveBeenCalledWith({ type: 'showTip', seriesIndex: 0, dataIndex: 0 })
    wrapper.unmount()
    expect(plot.dispose).toHaveBeenCalled()
  })

  it('对比图标明基准并提供可读取的正负涨跌幅', () => {
    const wrapper = mount(ChatAnswerChart, { props: { chart: {
      ...chart, type: 'bar', basis: '当日收盘相对开盘', labels: ['招商银行', '格力电器'],
      series: [{ name: '涨跌幅', values: [2.56, -0.82] }],
    } } })
    expect(wrapper.get('figcaption').text()).toContain('当日收盘相对开盘')
    expect(wrapper.get('figure').text()).toContain('格力电器 -0.82%')
    expect(wrapper.find('select').exists()).toBe(false)
  })

  it('日线坐标轴简写月日，精确日期和收盘价仍可选读', async () => {
    const dates = ['2026-12-02', '2026-12-03', '2026-12-04']
    const wrapper = mount(ChatAnswerChart, { props: { chart: {
      ...chart, unit: '元', date: dates[2], labels: dates,
      series: [{ name: '收盘价', values: [89.08, 89.09, 80.58] }],
    } } })
    await nextTick()
    const axis = plot.setOption.mock.calls[0][0].xAxis
    expect(axis.data).toEqual(dates)
    expect(axis.axisLabel.formatter(dates[0])).toBe('12-02')
    expect(axis.axisLabel.formatter('09:50')).toBe('09:50')
    const select = wrapper.get('select[aria-label="选择交易日"]')
    expect(select.findAll('option').map(item => item.text())).toEqual(dates)
    await select.setValue('0')
    expect(wrapper.text()).toContain('89.08 元')
  })
})
