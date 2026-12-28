import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'

const mocks = vi.hoisted(() => ({
  getDataSourceSettings: vi.fn(),
  updateDataSource: vi.fn(),
  getAccountHealth: vi.fn(),
  connectAccount: vi.fn(),
  getObservabilityStatus: vi.fn(),
  updateObservability: vi.fn(),
  get: vi.fn(),
}))

vi.mock('@/api/settings', () => ({
  getDataSourceSettings: mocks.getDataSourceSettings,
  updateDataSource: mocks.updateDataSource,
}))
vi.mock('@/api/account', () => ({
  getAccountHealth: mocks.getAccountHealth,
  connectAccount: mocks.connectAccount,
}))
vi.mock('@/api/observability', () => ({
  getObservabilityStatus: mocks.getObservabilityStatus,
  updateObservability: mocks.updateObservability,
}))
vi.mock('@/api/client', () => ({ get: mocks.get }))
vi.mock('@/components/settings/SystemHealthCard.vue', () => ({
  default: { name: 'SystemHealthCard', template: '<div data-test="system-health" />' },
}))
vi.mock('@/components/settings/McpServicesCard.vue', () => ({
  default: { template: '<div>MCP 服务</div>' },
}))
vi.mock('@/components/settings/RotationConceptPool.vue', () => ({
  default: { template: '<div data-test="concept-pool" />' },
}))
vi.mock('@/components/settings/ModelPricingCard.vue', () => ({
  default: { name: 'ModelPricingCard', template: '<div data-test="model-pricing" />' },
}))

import SettingsPage from '../SettingsPage.vue'
import { useHoldingsStore } from '@/stores/holdings'

describe('SettingsPage QMT 手动停用', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.getDataSourceSettings.mockResolvedValue({
      code: 200,
      data: {
        active: 'qmt_shared',
        revision: 'rev-1',
        reload_pending: false,
        available: ['qmt_shared'],
        qmt_shared: {
          enabled: true,
          auto_inject: true,
          loader_memory: 'SentinelQmtLoaderV1',
          request_memory: 'QmtPickerReqV1',
          result_memory: 'QmtPickerResV1',
          data_path: 'client/logs/qmt_shared_data.jsonl',
          request_timeout: 15,
          account_type: 'STOCK',
          account_id: '',
        },
      },
    })
    mocks.getAccountHealth.mockResolvedValue({
      code: 200,
      data: {
        connected: false, disabled: false, source: 'qmt_shared',
        account_id: '', last_check: '', error: '',
      },
    })
    mocks.getObservabilityStatus.mockResolvedValue(null)
    mocks.updateDataSource.mockResolvedValue({
      code: 200,
      msg: 'QMT 已手动停用',
      data: { active: 'qmt_shared', revision: 'rev-2', connected: false, disabled: true },
    })
  })

  it('可以手动停用 QMT，并禁用立即连接按钮', async () => {
    const wrapper = mount(SettingsPage, {
      global: { plugins: [createPinia()] },
    })
    await flushPromises()

    const toggle = wrapper.get('[data-test="qmt-enabled-toggle"]')
    expect(wrapper.text()).not.toContain('飞书机器人')
    expect(mocks.get.mock.calls.some(([url]) => url.startsWith('/api/local/feishu/'))).toBe(false)
    await toggle.setValue(false)
    await flushPromises()

    expect(mocks.updateDataSource).toHaveBeenCalledWith({ revision: 'rev-1', qmt_shared: { enabled: false } })
    expect(wrapper.text()).toContain('QMT 已手动停用')
    expect(wrapper.text()).toContain('后台不再发起请求')

    const connectButton = wrapper.findAll('button').find(btn => btn.text().includes('手动连接'))
    expect(connectButton?.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('读取配置失败不允许默认值写回，重试后可编辑，连接检查独立报错', async () => {
    mocks.getDataSourceSettings.mockRejectedValueOnce(new Error('配置暂不可读'))
    mocks.getAccountHealth.mockRejectedValue(new Error('连接检查超时'))
    const wrapper = mount(SettingsPage, { global: { plugins: [createPinia()] } })
    await flushPromises()
    expect(wrapper.text()).toContain('配置暂不可读')
    expect(wrapper.find('[data-test="qmt-enabled-toggle"]').exists()).toBe(false)
    expect(wrapper.findAll('button').some(b => b.text() === '保存配置')).toBe(false)
    await wrapper.get('[data-test="retry-source"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('连接检查超时')
    expect(wrapper.find('[data-test="qmt-enabled-toggle"]').exists()).toBe(true)
    expect(mocks.updateDataSource).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('拒绝切换时展示后端说明并保留输入，保存中禁止其它操作', async () => {
    let finish!: () => void
    mocks.updateDataSource.mockImplementationOnce(() => new Promise((_resolve, reject) => {
      finish = () => reject({ response: { data: { code: 409, msg: '当前账户仍有关联计划' } } })
    }))
    const wrapper = mount(SettingsPage, { global: { plugins: [createPinia()] } })
    await flushPromises()
    const field = wrapper.get<HTMLInputElement>('#qmt-account')
    await field.setValue('TEST-A')
    await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
    expect(wrapper.get('[data-test="qmt-enabled-toggle"]').attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('button').find(b => b.text() === '手动连接')!.attributes('disabled')).toBeDefined()
    finish()
    await flushPromises()
    expect(wrapper.text()).toContain('当前账户仍有关联计划')
    expect(field.element.value).toBe('TEST-A')
    wrapper.unmount()
  })

  it('成功切换后撤下旧账户并从服务器重读脱敏配置', async () => {
    const pinia = createPinia()
    const wrapper = mount(SettingsPage, { global: { plugins: [pinia] } })
    const store = useHoldingsStore(pinia)
    store.asset = { total_asset: 300, cash: 300, market_value: 0 }
    await flushPromises()
    mocks.updateDataSource.mockResolvedValueOnce({
      code: 200, data: { active: 'qmt_shared', connected: true, disabled: false, account_changed: true },
    })
    await wrapper.get('#qmt-account').setValue('TEST-B')
    await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
    await flushPromises()
    expect(store.asset).toBeNull()
    expect(mocks.getDataSourceSettings).toHaveBeenCalledTimes(2)
    expect(mocks.getAccountHealth).toHaveBeenCalledTimes(2)
    expect(wrapper.get<HTMLInputElement>('#qmt-account').element.value).not.toContain('TEST-B')
    wrapper.unmount()
  })

  it('保存页收到自己的账户变更通知仍按成功回执核对配置', async () => {
    const pinia = createPinia()
    const wrapper = mount(SettingsPage, { global: { plugins: [pinia] } })
    const store = useHoldingsStore(pinia)
    await flushPromises()
    mocks.updateDataSource.mockImplementationOnce(async () => {
      store.resetAccount(false)
      return { code: 200, data: { connected: true, account_changed: true, revision: 'rev-7' } }
    })
    await wrapper.get('#qmt-account').setValue('TEST-NOTIFIED')
    await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('账户配置已更新')
    expect(wrapper.text()).not.toContain('保存失败')
    wrapper.unmount()
  })

  it('只提交改动的可写项，保存超时不提交掩码，使用开关操作后的配置版本', async () => {
    const res = await mocks.getDataSourceSettings()
    res.data.qmt_shared.account_id = '11****22'
    const wrapper = mount(SettingsPage, { global: { plugins: [createPinia()] } })
    await flushPromises()
    await wrapper.get('#qmt-timeout').setValue('18')
    await wrapper.get('[data-test="qmt-enabled-toggle"]').setValue(false)
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
    await flushPromises()
    expect(mocks.updateDataSource.mock.calls).toEqual([
      [{ revision: 'rev-1', qmt_shared: { enabled: false } }],
      [{ revision: 'rev-2', active: 'qmt_shared', qmt_shared: { request_timeout: 18 } }],
    ])
    wrapper.unmount()
  })

  it.each(['save', 'toggle'])('配置版本冲突时重新读取并撤下账户，不自动重提 %s', async mode => {
    const pinia = createPinia()
    const wrapper = mount(SettingsPage, { global: { plugins: [pinia] } })
    const store = useHoldingsStore(pinia)
    store.asset = { total_asset: 300, cash: 300, market_value: 0 }
    await flushPromises()
    const res = await mocks.getDataSourceSettings()
    mocks.getDataSourceSettings.mockResolvedValueOnce({
      code: 200, data: { ...res.data, revision: 'rev-3', qmt_shared: { ...res.data.qmt_shared, account_id: '55****66' } },
    })
    const conflict = { code: 409, msg: '数据源配置已变更，请重新核对',
      data: { reason_code: 'data_source_revision_conflict', configuration_saved: false } }
    if (mode === 'save') {
      mocks.updateDataSource.mockRejectedValueOnce({ response: { status: 409, data: conflict } })
      await wrapper.get('#qmt-account').setValue('  TEST-D  ')
      await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
      expect(mocks.updateDataSource).toHaveBeenCalledWith({
        revision: 'rev-1', active: 'qmt_shared', qmt_shared: { account_id: 'TEST-D' },
      })
    } else {
      mocks.updateDataSource.mockResolvedValueOnce(conflict)
      await wrapper.get('[data-test="qmt-enabled-toggle"]').setValue(false)
    }
    await flushPromises()
    expect(mocks.updateDataSource).toHaveBeenCalledTimes(1)
    expect(store.asset).toBeNull()
    expect(wrapper.get<HTMLInputElement>('#qmt-account').element.value).toBe('55****66')
    expect(wrapper.text()).toContain('请重新核对')
    expect(wrapper.find('[data-test="retry-apply"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('保存响应丢失时撤下旧账户并读取服务器结果，避免自动重提', async () => {
    const pinia = createPinia()
    const wrapper = mount(SettingsPage, { global: { plugins: [pinia] } })
    const store = useHoldingsStore(pinia)
    await flushPromises()
    store.summary = { trade_date: '2026-12-21' } as any
    const original = await mocks.getDataSourceSettings()
    mocks.getDataSourceSettings.mockResolvedValueOnce({ code: 200, data: { ...original.data, revision: 'rev-7',
      qmt_shared: { ...original.data.qmt_shared, account_id: '71****25' } } })
    mocks.updateDataSource.mockRejectedValueOnce(new Error('请求超时，连接已关闭'))
    await wrapper.get('#qmt-account').setValue('TEST-ACCOUNT')
    await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
    await flushPromises()
    expect(store.summary).toBeNull()
    expect(mocks.updateDataSource).toHaveBeenCalledTimes(1)
    expect(wrapper.get<HTMLInputElement>('#qmt-account').element.value).toBe('71****25')
    expect(wrapper.text()).toContain('重新读取')
    wrapper.unmount()
  })

  it('拒绝提交缺少版本的配置', async () => {
    const res = await mocks.getDataSourceSettings()
    delete res.data.revision
    const wrapper = mount(SettingsPage, { global: { plugins: [createPinia()] } })
    await flushPromises()
    expect(wrapper.text()).toContain('配置版本')
    expect(wrapper.find('[data-test="qmt-enabled-toggle"]').exists()).toBe(false)
    expect(mocks.updateDataSource).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('配置已落盘但重建失败时撤下旧账户，重试只发送重建请求', async () => {
    const pinia = createPinia()
    const wrapper = mount(SettingsPage, { global: { plugins: [pinia] } })
    const store = useHoldingsStore(pinia)
    store.asset = { total_asset: 300, cash: 300, market_value: 0 }
    await flushPromises()
    const source = await mocks.getDataSourceSettings()
    mocks.getDataSourceSettings.mockResolvedValue({
      ...source, data: { ...source.data, revision: 'rev-2', reload_pending: true },
    })
    mocks.updateDataSource.mockResolvedValueOnce({
      code: 500, msg: '配置已保存，但数据源重建失败，请重新应用设置。',
      data: { reason_code: 'data_source_reload_failed', configuration_saved: true, account_changed: true },
    }).mockResolvedValueOnce({
      code: 200, data: { active: 'qmt_shared', connected: true, disabled: false, account_changed: true },
    })
    await wrapper.get('#qmt-account').setValue('TEST-C')
    await wrapper.findAll('button').find(b => b.text() === '保存配置')!.trigger('click')
    await flushPromises()
    expect(store.asset).toBeNull()
    expect(wrapper.text()).toContain('配置已保存，但数据源重建失败')
    store.resetAccount(false)
    await flushPromises()
    expect(wrapper.text()).toContain('配置已保存，但数据源重建失败')
    mocks.getDataSourceSettings.mockResolvedValue({
      ...source, data: { ...source.data, revision: 'rev-2', reload_pending: false },
    })
    await wrapper.get('[data-test="retry-apply"]').trigger('click')
    await flushPromises()
    expect(mocks.updateDataSource).toHaveBeenLastCalledWith({})
    expect(wrapper.find('[data-test="retry-apply"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('重新打开设置能发现待应用状态，其他标签页成功后核对并收起重试入口', async () => {
    const source = await mocks.getDataSourceSettings()
    mocks.getDataSourceSettings.mockResolvedValue({
      ...source, data: { ...source.data, reload_pending: true },
    })
    const pinia = createPinia()
    const wrapper = mount(SettingsPage, { global: { plugins: [pinia] } })
    await flushPromises()

    expect(wrapper.get('[data-test="retry-apply"]').text()).toBe('重新应用')
    expect(wrapper.text()).toContain('当前配置尚未应用完成')
    mocks.getDataSourceSettings.mockResolvedValue(source)
    useHoldingsStore(pinia).resetAccount(false)
    await flushPromises()

    expect(wrapper.find('[data-test="retry-apply"]').exists()).toBe(false)
    expect(mocks.updateDataSource).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('停用失败恢复实际开关且在操作处说明原因', async () => {
    mocks.updateDataSource.mockResolvedValueOnce({ code: 503, msg: '服务没有接受配置' })
    const wrapper = mount(SettingsPage, { global: { plugins: [createPinia()] } })
    await flushPromises()
    const toggle = wrapper.get<HTMLInputElement>('[data-test="qmt-enabled-toggle"]')
    await toggle.setValue(false)
    await flushPromises()
    expect(toggle.element.checked).toBe(true)
    expect(wrapper.text()).toContain('服务没有接受配置')
    wrapper.unmount()
  })

  it('只读字段在界面上禁用', async () => {
    const wrapper = mount(SettingsPage, {
      global: { plugins: [createPinia()] },
    })
    await flushPromises()
    const inputs = wrapper.findAll('input.input')
    const disabledCount = inputs.filter(i => (i.element as HTMLInputElement).disabled).length
    expect(disabledCount).toBeGreaterThanOrEqual(3)
    wrapper.unmount()
  })

  it('保存配置会传递 active=qmt_shared 与共享内存配置', async () => {
    const wrapper = mount(SettingsPage, {
      global: { plugins: [createPinia()] },
    })
    await flushPromises()

    const saveButton = wrapper.findAll('button')
      .find(btn => btn.text().includes('保存配置'))
    expect(saveButton).toBeTruthy()
    await saveButton!.trigger('click')
    await flushPromises()

    expect(mocks.updateDataSource).toHaveBeenCalledWith(
      expect.objectContaining({ active: 'qmt_shared' }),
    )
    wrapper.unmount()
  })

  it('两个观测开关分别落配置，失败时继续显示服务端接受的配置', async () => {
    mocks.getObservabilityStatus.mockResolvedValue({
      code: 200,
      data: {
        tracing: { enabled: false, initialized: false, endpoint: 'console', sample_rate: 0.4 },
        metrics: { enabled: true, available: true, endpoint: '/metrics' },
      },
    })
    mocks.updateObservability
      .mockResolvedValueOnce({ code: 200 })
      .mockResolvedValueOnce({ code: 500, msg: '指标配置保存失败' })
    const wrapper = mount(SettingsPage, { global: { plugins: [createPinia()] } })
    await flushPromises()
    const [tracing, metrics] = wrapper.findAll('.obs-item')
    expect(tracing.text()).toContain('未启用')
    expect(metrics.text()).toContain('已启用')
    await tracing.get('input').setValue(true)
    await flushPromises()
    expect(tracing.text()).toContain('已启用')
    expect(wrapper.text()).toContain('已保存，重启后端后生效')
    await metrics.get('input').setValue(false)
    await flushPromises()
    expect(wrapper.text()).toContain('指标配置保存失败')
    expect(metrics.text()).toContain('已启用')
    expect(metrics.get<HTMLInputElement>('input').element.checked).toBe(true)
    expect(tracing.text()).toContain('已启用')
    expect(mocks.updateObservability.mock.calls).toEqual([
      [{ tracing_enabled: true }], [{ metrics_enabled: false }],
    ])
    wrapper.unmount()
  })
})
