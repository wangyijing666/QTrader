import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { loadHoldingRisk, type HoldingRisk } from '@/api/closeFactors'
import HoldingFactorRisk from '../holdings/HoldingFactorRisk.vue'

vi.mock('@/api/closeFactors', async (original) => ({
  ...await original<typeof import('@/api/closeFactors')>(), loadHoldingRisk: vi.fn(),
}))
const date = '2026-12-04'
const report: HoldingRisk = {
  status: 'ready', scope: 'current', trade_date: date, input_version: 'a'.repeat(64), read_at: date + 'T16:00:00+08:00',
  source: 'QMT', position_status: 'available', total_value: 5000, held_count: 2, excluded_count: 1, cutoff: 20,
  factor_issue: null, risks: [{ key: 'low_natr_14d', covered_count: 1, covered_value: 3000, exposed_value: 3000,
    exposure_pct: 60, contributors: [{ code: '000001.SZ', name: '平安银行', industry: '银行', weight_pct: 60,
      market_value: 3000, raw: -.05, percentile: 12, peer_count: 6 }],
    gaps: [{ code: '920088.BJ', name: null, industry: null, weight_pct: 40, market_value: 2000, reason: '行业缺证' }] }],
}
async function open() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: HoldingFactorRisk }, { path: '/stock/:code', component: { template: '<div />' } },
  ] })
  await router.push('/')
  const page = mount(HoldingFactorRisk, { global: { plugins: [router] } })
  await flushPromises()
  return { page, router }
}
beforeEach(() => vi.resetAllMocks())

it('列出已确认的暴露、覆盖、贡献股和可刷新回读的因子链接', async () => {
  vi.mocked(loadHoldingRisk).mockResolvedValue({ code: 200, data: report })
  const { page } = await open()
  expect(page.text()).toContain('60.00%')
  expect(page.text()).toContain('部分覆盖')
  expect(page.text()).toContain('行业缺证')
  const link = page.get('a[href*="/stock/000001.SZ"]').attributes('href')
  expect(link).toContain('factor=low_natr_14d')
  expect(link).toContain('factor_version=' + report.input_version)
  page.unmount()
})

it('真实空仓、指定日缺档和返回当前账户分别展示', async () => {
  vi.mocked(loadHoldingRisk).mockResolvedValueOnce({ code: 200, data: { ...report, position_status: 'empty',
    risks: [], total_value: 0, held_count: 0 } }).mockResolvedValueOnce({ code: 200, data: { status: 'missing',
    trade_date: date, reason: '该日没有完整的盘后持仓归档' } }).mockResolvedValueOnce({ code: 200, data: report })
  const { page, router } = await open()
  expect(page.text()).toContain('已核验空仓')
  await page.get('input[type=date]').setValue(date)
  await flushPromises()
  expect(router.currentRoute.value.query.risk_date).toBe(date)
  expect(page.text()).toContain('没有完整的盘后持仓归档')
  await page.get('button[data-current]').trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query.risk_date).toBeUndefined()
  expect(page.text()).toContain('平安银行')
  page.unmount()
})

it('持仓数量或市值改变时更新风险，相同持仓读数可复用', async () => {
  vi.mocked(loadHoldingRisk).mockResolvedValue({ code: 200, data: report })
  const { page } = await open()
  const initial = { stock_code: '000001.SZ', volume: 100, market_value: 3000 }
  await page.setProps({ positions: [initial], portfolioDate: date })
  const calls = vi.mocked(loadHoldingRisk).mock.calls.length
  await page.setProps({ positions: [{ ...initial }] })
  expect(loadHoldingRisk).toHaveBeenCalledTimes(calls)
  await page.setProps({ positions: [{ ...initial, volume: 200, market_value: 6000 }] })
  expect(loadHoldingRisk).toHaveBeenCalledTimes(calls + 1)
  page.unmount()
})
