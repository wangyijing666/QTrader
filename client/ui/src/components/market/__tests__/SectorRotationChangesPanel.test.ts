import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { getSectorRotationChanges, type SectorRotationChange, type SectorRotationChanges } from '@/api/sectorRotation'
import SectorRotationChangesPanel from '../SectorRotationChangesPanel.vue'

vi.mock('@/api/sectorRotation', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/sectorRotation')>(), getSectorRotationChanges: vi.fn(),
}))

const row: SectorRotationChange = {
  board_id: 'concept-BK0989', name: '储能概念', signals: ['divergence'], previous_state: { label: '强势延续' },
  state_label: '开始降温', state_streak: { days: 1, lower_bound: false, since: '2026-12-01' },
  outperformance: { days: 0, lower_bound: false, since: null }, return_pct: 5.17, excess_pp: 3.24, net_inflow_cny: -2_069_362_944,
  momentum: { appearances: 2, rank_threshold: 3, observed_sessions: 13, lookback_sessions: 15,
    consecutive_days: 0, streak_is_lower_bound: false, rank_change: null, since: null },
  fund_flow: { positive_days: 3, observed_days: 4, lookback_days: 5,
    daily: [{ trade_date: '2026-11-30', net_inflow_cny: 0 }, { trade_date: '2026-12-01', net_inflow_cny: -598_723_123 }] },
  participation: { breadth_pct: null, up_count: null, down_count: null, flat_count: null, valid_count: null, candidate_count: null,
    median_return_pct: null, top3_turnover_pct: null, top_contributors: [], reason: '缺少可核验的成分' },
  evidence_link: '/sector-rotation?board_id=concept-BK0989&version=117.2-r18',
}
const data: SectorRotationChanges = {
  status: 'partial', retrospective: true, trade_date: '2026-12-01', group: 'concept', window: 5,
  version: '117.2-r18', fund_version: 'fund-r40', counts: { strengthening: 0, continuing: 0, cooling: 1, divergence: 1 },
  coverage: { states_observed: 9, price_flow_pairs: 10, board_count: 10 }, rows: [row, { ...row, board_id: 'concept-BK1', name: '另一板块', signals: ['cooling'] }],
}

function open() {
  return mount(SectorRotationChangesPanel, { props: { date: '2026-12-01', group: 'concept', window: 5,
    version: '117.2-r18', fundVersion: 'fund-r40' }, global: { stubs: { RouterLink: RouterLinkStub } } })
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(getSectorRotationChanges).mockImplementation(async query => ({ code: 200, data: { ...data,
    rows: query.board_id ? [row] : data.rows,
  } }))
})

describe('日终轮动变化', () => {
  it('筛选价资分歧，展开同一版本的资金天数与成分缺口', async () => {
    const wrapper = open()
    await flushPromises()
    expect(wrapper.text()).toContain('含事后归档')
    expect(wrapper.text()).toContain('另一板块')
    await wrapper.get('input[value="divergence"]').setValue(true)
    expect(wrapper.text()).not.toContain('另一板块')
    expect(wrapper.text()).toContain('主力净额 -20.69 亿元')
    expect(wrapper.text()).toContain('自 2026-12-01')
    expect(getSectorRotationChanges).toHaveBeenCalledTimes(1)
    await wrapper.get('button[aria-expanded="false"]').trigger('click')
    await flushPromises()

    expect(getSectorRotationChanges).toHaveBeenLastCalledWith({ date: '2026-12-01', window: 5, group: 'concept',
      version: '117.2-r18', fund_version: 'fund-r40', board_id: row.board_id })
    expect(wrapper.text()).toContain('近 5 日主力净流入 3 日 · 已核验 4 日')
    expect(wrapper.text()).toContain('缺少可核验的成分')
    expect(wrapper.get('[aria-label="逐日主力净额"]').text()).toContain('0.00 亿元')
    expect(wrapper.get('button[aria-expanded="true"]').text()).toBe('收起证据')
    wrapper.unmount()
  })

  it('区分筛选无匹配与归档不存在', async () => {
    const wrapper = open()
    await flushPromises()
    await wrapper.get('input[value="strengthening"]').setValue(true)
    expect(wrapper.get('[role="status"]').text()).toContain('没有符合该筛选')
    vi.mocked(getSectorRotationChanges).mockResolvedValue({ code: 200, data: { ...data, trade_date: '2026-11-30',
      status: 'unavailable', rows: [], reason: '所选交易日没有可用的轮动收益归档' } })
    await wrapper.setProps({ date: '2026-11-30' })
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain('没有可用的轮动收益归档')
    wrapper.unmount()
  })
})
