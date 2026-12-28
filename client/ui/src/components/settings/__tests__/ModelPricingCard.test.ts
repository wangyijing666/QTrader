import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  getModelPricing: vi.fn(),
  updateModelPricing: vi.fn(),
  listAvailableModels: vi.fn(),
  listModelPrices: vi.fn(),
}))

vi.mock('@/api/settings', () => ({
  getModelPricing: mocks.getModelPricing,
  updateModelPricing: mocks.updateModelPricing,
  getDataSourceSettings: vi.fn(),
  updateDataSource: vi.fn(),
  listAvailableModels: mocks.listAvailableModels,
  listModelPrices: mocks.listModelPrices,
}))

import ModelPricingCard from '../ModelPricingCard.vue'

function payload() {
  return {
    code: 200,
    data: {
      model: {
        provider: 'openai',
        base_url: 'https://example.com/v1',
        model_name: 'm1',
        api_key: 'sec********23',
        api_key_set: true,
      },
      pricing_currency: 'CNY',
      currency_options: ['CNY'],
      pricing: {
        m1: {
          timezone: 'Asia/Shanghai',
          peak_days: [0, 1, 2, 3, 4],
          peak_periods: [{ start: '09:00', end: '12:00' }],
          peak: {
            input_cache_hit_per_1m: 0.04,
            input_cache_miss_per_1m: 2,
            output_per_1m: 8,
          },
          off_peak: {
            input_cache_hit_per_1m: 0.02,
            input_cache_miss_per_1m: 1,
            output_per_1m: 4,
          },
        },
        m2: {
          input_cache_hit_per_1m: 0.01,
          input_cache_miss_per_1m: 0.5,
          output_per_1m: 1.5,
        },
      },
      restart_required: false,
    },
  }
}

describe('ModelPricingCard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getModelPricing.mockResolvedValue(payload())
    mocks.updateModelPricing.mockResolvedValue({
      ...payload(),
      msg: '已保存',
      data: { ...payload().data, restart_required: false },
    })
    mocks.listAvailableModels.mockResolvedValue({
      code: 200,
      data: { ok: true, models: ['m1', 'm2', 'kimi-k3'], reason: '' },
    })
    mocks.listModelPrices.mockResolvedValue({
      code: 200,
      data: {
        ok: true,
        currency: 'CNY',
        source_currency: 'USD',
        rate: 7.2,
        models: { m1: { input_cache_miss_per_1m: 2.16, output_per_1m: 8.64 } },
        reason: '',
      },
    })
  })

  it('渲染当前模型与峰谷/统一价两种配置', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    expect(wrapper.text()).toContain('模型与成本')
    expect(wrapper.text()).toContain('CNY')
    const blocks = wrapper.findAll('.model-block')
    expect(blocks).toHaveLength(2)
    expect(blocks[0].text()).toContain('高峰时段')
    expect(blocks[0].text()).toContain('空闲时段')
    expect(blocks[1].text()).not.toContain('高峰时段')
    wrapper.unmount()
  })

  it('切换为统一价后显示三个价格输入', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.findAll('.mode-select')[0].setValue('uniform')
    const first = wrapper.findAll('.model-block')[0]
    expect(first.findAll('input[type="number"]')).toHaveLength(3)
    expect(first.text()).not.toContain('高峰时段')
    wrapper.unmount()
  })

  it('支持添加与删除模型', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.findAll('button').find(button => button.text().includes('添加模型'))!.trigger('click')
    expect(wrapper.findAll('.model-block')).toHaveLength(3)

    const removeButtons = wrapper.findAll('.model-block')[2].findAll('button')
      .filter(button => button.text() === '删除')
    await removeButtons[0].trigger('click')
    expect(wrapper.findAll('.model-block')).toHaveLength(2)
    wrapper.unmount()
  })

  it('保存时提交模型与价格，API Key 留空不提交', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.find('.btn-primary').trigger('click')
    await flushPromises()

    expect(mocks.updateModelPricing).toHaveBeenCalledTimes(1)
    const body = mocks.updateModelPricing.mock.calls[0][0]
    expect(body.model.model_name).toBe('m1')
    expect(body.model).not.toHaveProperty('api_key')
    expect(body.pricing_currency).toBe('CNY')
    expect(body.pricing.m1.peak.output_per_1m).toBe(8)
    expect(body.pricing.m1.off_peak.output_per_1m).toBe(4)
    expect(body.pricing.m1.peak_periods).toEqual([{ start: '09:00', end: '12:00' }])
    expect(body.pricing.m2.output_per_1m).toBe(1.5)
    expect(wrapper.text()).toContain('已保存')
    wrapper.unmount()
  })

  it('负数价格阻止保存并显示错误', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    const first = wrapper.findAll('.model-block')[0]
    const priceInputs = first.findAll('input[type="number"]')
    await priceInputs[2].setValue('-1')
    await wrapper.find('.btn-primary').trigger('click')
    await flushPromises()

    expect(mocks.updateModelPricing).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('必须是非负数字')
    wrapper.unmount()
  })

  it('非法时段阻止保存并显示错误', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    const first = wrapper.findAll('.model-block')[0]
    await first.find('.time-input').setValue('25:00')
    await wrapper.find('.btn-primary').trigger('click')
    await flushPromises()

    expect(mocks.updateModelPricing).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('时段必须是 HH:MM')
    wrapper.unmount()
  })

  // ── spec 101：一键获取模型列表 ──

  it('点击获取模型列表后展示可选模型', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.find('.btn-fetch-models').trigger('click')
    await flushPromises()

    expect(mocks.listAvailableModels).toHaveBeenCalledTimes(1)
    const options = wrapper.findAll('.model-option')
    expect(options.length).toBe(3)
    expect(wrapper.find('.model-select-current').exists()).toBe(true)
  })

  it('选中下拉里的模型会填入主模型名并可保存', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.find('.btn-fetch-models').trigger('click')
    await flushPromises()

    await wrapper.find('.model-select-current').setValue('kimi-k3')
    await wrapper.find('.btn-primary').trigger('click')
    await flushPromises()

    const body = mocks.updateModelPricing.mock.calls[0][0]
    expect(body.model.model_name).toBe('kimi-k3')
    wrapper.unmount()
  })

  it('获取列表失败时展示原因且不影响手动输入', async () => {
    mocks.listAvailableModels.mockResolvedValue({
      code: 200,
      data: { ok: false, models: [], reason: '获取模型列表失败：Timeout' },
    })
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.find('.btn-fetch-models').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('获取模型列表失败')
    // 手动输入仍然可用
    const nameInput = wrapper.find('input[placeholder="deepseek-v4.1-flash"]')
    expect(nameInput.exists()).toBe(true)
    await nameInput.setValue('manual-model')
    await wrapper.find('.btn-primary').trigger('click')
    await flushPromises()
    expect(mocks.updateModelPricing.mock.calls[0][0].model.model_name).toBe('manual-model')
    wrapper.unmount()
  })

  it('下拉列表为空时不崩溃', async () => {
    mocks.listAvailableModels.mockResolvedValue({
      code: 200,
      data: { ok: true, models: [], reason: '' },
    })
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.find('.btn-fetch-models').trigger('click')
    await flushPromises()

    expect(wrapper.findAll('.model-option')).toHaveLength(0)
    expect(wrapper.text()).toContain('没有返回可用模型')
    wrapper.unmount()
  })

  // ── spec 101：价格自动填充 ──

  it('点击获取价格后按模型名填充统一价', async () => {
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    await wrapper.find('.btn-fetch-prices').trigger('click')
    await flushPromises()

    expect(mocks.listModelPrices).toHaveBeenCalledTimes(1)
    const first = wrapper.findAll('.model-block')[0]
    const numbers = first.findAll('input[type="number"]')
    // m1 在 mock 里给了 miss=2.16 / output=8.64（统一价三格：hit/miss/output）
    expect((numbers[1].element as HTMLInputElement).value).toBe('2.16')
    expect((numbers[2].element as HTMLInputElement).value).toBe('8.64')
    wrapper.unmount()
  })

  it('价格获取失败时保留原有手填值', async () => {
    mocks.listModelPrices.mockResolvedValue({
      code: 200,
      data: {
        ok: false, currency: 'CNY', source_currency: 'USD', rate: 7.2,
        models: {}, reason: '获取价格失败：network',
      },
    })
    const wrapper = mount(ModelPricingCard)
    await flushPromises()

    const before = wrapper.findAll('.model-block')[1]
      .findAll('input[type="number"]')[1].element as HTMLInputElement
    const beforeValue = before.value

    await wrapper.find('.btn-fetch-prices').trigger('click')
    await flushPromises()

    const after = wrapper.findAll('.model-block')[1]
      .findAll('input[type="number"]')[1].element as HTMLInputElement
    expect(after.value).toBe(beforeValue)
    expect(wrapper.text()).toContain('获取价格失败')
    wrapper.unmount()
  })
})
