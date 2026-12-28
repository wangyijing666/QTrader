import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { getSectorRotation, getSectorRotationChanges, getSectorRotationMatrix, type SectorRotationData } from '@/api/sectorRotation'
import SectorRotationPage from '../SectorRotationPage.vue'
import { loadIndustryClose } from '@/api/closeFactors'

vi.mock('@/api/closeFactors', async (original) => ({
  ...await original<typeof import('@/api/closeFactors')>(), loadIndustryClose: vi.fn(),
}))

vi.mock('@/api/sectorRotation', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/sectorRotation')>(), getSectorRotation: vi.fn(), getSectorRotationMatrix: vi.fn(),
  getSectorRotationChanges: vi.fn(),
}))

const snapshot: SectorRotationData = {
  status: 'partial', trade_date: '2026-12-01', mode: 'daily', group: 'industry', window: 5,
  as_of: '2026-12-01T15:00:00+08:00', version: 'r2', benchmark: { name: '沪深 300', return_pct: 2.3 },
  coverage: { board_count: 5, ranked_count: 4, market_ready: true, mapped_count: 99, market_count: 101 },
  rows: [{
    board_id: 'industry:power', name: '电力设备', rank: 1, return_pct: 5, excess_pp: 2.7, breadth_pct: 76,
    amount: 24560120000, amount_share_pct: 4.5, amount_share_change_pp: 0, concentration_pct: 32,
    valid_count: 19, candidate_count: 20, state: 'strengthening', state_label: '转强／接棒候选',
    rank_history: [{ trade_date: '2026-11-30', rank: 3, excess_pp: -1.2, ranked_count: 4, comparable: true, reason_code: null }],
    evidence: { windows: { 5: { dates: ['2026-11-24', '2026-12-01'], members: [{
      code: '000001.SZ', return_pct: 2.5, contribution_pp: 0.08, amount: 600000000, reason_code: null,
    }] } } },
  }],
}

async function open(path = '/sector-rotation') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/sector-rotation', component: SectorRotationPage },
    { path: '/data-center', component: { template: '<div />' } },
    { path: '/stock/:code', component: { template: '<div />' } },
  ] })
  await router.push(path)
  const wrapper = mount(SectorRotationPage, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(loadIndustryClose).mockResolvedValue({ code: 200, data: { status: 'missing',
    trade_date: '2026-12-01', reason: '收盘因子尚未归档' } })
  vi.mocked(getSectorRotationChanges).mockImplementation(async query => ({ code: 200, data: {
    status: 'ready', trade_date: query.date, group: query.group, window: query.window, version: query.version ?? null,
    fund_version: query.fund_version ?? null, counts: { strengthening: 0, continuing: 0, cooling: 0, divergence: 0 }, rows: [],
  } }))
  const current = { ...snapshot.rows![0], rise_streak: 3, rise_streak_is_lower_bound: false }
  vi.mocked(getSectorRotationMatrix).mockResolvedValue({ code: 200, data: { columns: [
    { date: '2026-12-01', status: 'partial', version: 'r2', rows: [{ ...current, rank: 1 }] },
    { date: '2026-11-30', status: 'ready', version: 'r7', rows: [
      { ...current, board_id: 'industry:health', name: '医药', rank: 1, return_pct: -0.4, excess_pp: -1.1,
        rise_streak: 2, rise_streak_is_lower_bound: true },
      { ...current, name: '电力设备', rank: 1, rise_streak: 0 },
    ] },
    { date: '2026-11-27', status: 'unavailable', rows: [] },
  ] } })
})

describe('板块轮动', () => {
  it('在行业榜展示两个样本分母，点击查看同日期同版的逐股证据', async () => {
    const bid = snapshot.rows![0].board_id
    const factorVersion = 'd'.repeat(64)
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: snapshot })
    vi.mocked(loadIndustryClose).mockImplementation(async (day, industry, window, board) => ({ code: 200, data: {
      status: 'ready', trade_date: day, industry_version: industry, input_version: factorVersion, window,
      boards: { [bid]: { name: '电力设备', dates: ['2026-11-24', day], mapped_count: 20, return_count: 19,
        momentum_count: 18, joint_count: 17, positive_count: 9, median_return_pct: 0, positive_pct: 50,
        members: board ? [{ code: '000001.SZ', name: '股票', return_pct: 0, momentum_63d: null,
          return_reason: null, momentum_reason: '连续日线不足' }] : undefined } },
    } }))
    const { wrapper, router } = await open()
    expect(wrapper.get('.rotation-leader').text()).toContain('收益中位数 0.00%')
    expect(wrapper.get('.rotation-leader').text()).toContain('63 日正动量 50.00%')
    await wrapper.get('a[data-board-id="industry:power"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.factor_version).toBe(factorVersion)
    const proof = wrapper.get('table[aria-label="行业确认逐股证据"]')
    expect(proof.text()).toContain('连续日线不足')
    expect(proof.get('a').attributes('href')).toContain('factor_version=' + factorVersion)
    await wrapper.get('#rotation-group').setValue('concept')
    await flushPromises()
    expect(wrapper.find('table[aria-label="行业确认逐股证据"]').exists()).toBe(false)
    wrapper.unmount()
  })
  it.each(['industry', 'concept'] as const)('在 %s 榜同时显示两项指标，切换时按另一项重排', async group => {
    const isConcept = group === 'concept'
    const original = snapshot.rows![0]
    const labels = isConcept ? ['稀土永磁', '光刻机'] : ['电力设备', '机械设备']
    const priceIds = isConcept ? ['concept-BK0578', 'concept-BK0900'] : ['industry:power', 'industry:machines']
    const fundIds = isConcept ? priceIds : ['industry-BK1234', 'industry-BK2345']
    const priceVersion = '117.2-r7'
    const fundVersion = 'fund-r9'
    function list(fund: boolean) {
      return [0, 1].map(i => ({ ...original, name: labels[i], board_id: (fund ? fundIds : priceIds)[i],
        comparison_board_id: (fund ? priceIds : fundIds)[i], return_pct: i === 0 ? 5 : -2,
        net_inflow_cny: i === 0 ? -125_000_000 : 360_000_000, rank: fund ? (i === 1 ? 1 : 2) : i + 1,
        rise_streak: 0, rise_streak_is_lower_bound: false }))
        .sort((a, b) => a.rank - b.rank)
    }
    vi.mocked(getSectorRotation).mockImplementation(async query => {
      const fund = query.metric === 'fund_flow'
      const rows = list(fund)
      return { code: 200, data: { ...snapshot, group, trade_date: query.date ?? '2026-12-01', window: query.window ?? null,
        metric: query.metric, version: query.version ?? (fund ? fundVersion : priceVersion),
        comparison_version: query.comparison_version ?? (fund ? priceVersion : fundVersion),
        rows: query.board_id ? rows.filter(row => row.board_id === query.board_id) : rows } }
    })
    vi.mocked(getSectorRotationMatrix).mockImplementation(async query => {
      const fund = query.metric === 'fund_flow'
      return { code: 200, data: { metric: query.metric, direction: query.direction, columns: [
        { date: '2026-12-01', status: 'ready', version: fund ? fundVersion : priceVersion,
          comparison_version: fund ? priceVersion : fundVersion, rows: list(fund) },
        { date: '2026-11-30', status: 'ready', version: fund ? 'fund-r8' : '117.2-r6',
          comparison_version: fund ? '117.2-r6' : 'fund-r8', rows: list(fund) },
      ] } }
    })
    const { wrapper, router } = await open(`/sector-rotation?group=${group}&window=3`)
    const ranking = () => wrapper.get('[aria-label="交易日排行矩阵"]')
    const firstCell = () => ranking().get('tbody tr:first-child td:first-of-type a')
    expect(firstCell().text()).toContain(labels[0])
    expect(firstCell().get('.rotation-return-value').text()).toContain('+5.00%')
    expect(firstCell().get('.rotation-fund-value').text()).toContain('-1.25 亿元')
    expect(wrapper.get('.rotation-leader').text()).toContain('-1.25 亿元')

    await wrapper.get('#rotation-measure').setValue('fund_flow')
    await flushPromises()

    expect(router.currentRoute.value.query).toMatchObject({ group, window: '3', date: '2026-12-01',
      measure: 'fund_flow', version: fundVersion, comparison_version: priceVersion })
    expect(firstCell().text()).toContain(labels[1])
    expect(firstCell().get('.rotation-return-value').text()).toContain('-2.00%')
    expect(firstCell().get('.rotation-fund-value').text()).toContain('+3.60 亿元')
    expect(wrapper.get('.rotation-leader').text()).toContain('-2.00%')
    expect(wrapper.get('table[aria-label="资金净额明细"]').text()).toContain('区间涨跌幅')

    await ranking().get('tbody tr:first-child td:last-child a').trigger('click')
    await flushPromises()
    await wrapper.get('#rotation-measure').setValue('return')
    await flushPromises()

    expect(router.currentRoute.value.query).toMatchObject({ date: '2026-11-30', board_id: priceIds[1],
      version: '117.2-r6', comparison_version: 'fund-r8', anchor_date: '2026-12-01', anchor_version: priceVersion,
      anchor_comparison_version: fundVersion })
    expect(getSectorRotation).toHaveBeenCalledWith({ date: '2026-11-30', group, window: 3, board_id: priceIds[1],
      version: '117.2-r6', comparison_version: 'fund-r8' })
    expect(wrapper.get('table[aria-label="板块详情指标"]').text()).toContain('+3.60 亿元')
    wrapper.unmount()
  })

  it('默认读取最新日终，展示实际版本、样本和历史排名，点击下钻将版本锁定在链接', async () => {
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: snapshot })
    const { wrapper, router } = await open()

    expect(getSectorRotation).toHaveBeenCalledWith({ group: 'industry', window: 5 })
    expect(wrapper.text()).toContain('2026-12-01')
    expect(wrapper.text()).toContain('4 / 5')
    expect(wrapper.text()).toContain('2.70 个百分点')
    expect(wrapper.text()).toContain('19 / 20')
    expect(wrapper.text()).toContain('245.60 亿元')
    expect(getSectorRotationMatrix).toHaveBeenCalledWith({ date: '2026-12-01', version: 'r2', group: 'industry', window: 5, direction: 'up' })
    const ranking = wrapper.get('[aria-label="近 5 个交易日排名"]')
    expect(ranking.get('a[href*="date=2026-12-01"]').text()).toContain('连涨 3 日')
    expect(ranking.get('a[href*="date=2026-11-30"][href*="board_id=industry:power"]').text()).not.toContain('连涨')
    expect(ranking.findAll('thead th').map(th => th.text())).toEqual(['排名', '12-01', '11-30', '11-27'])
    expect(ranking.text()).toContain('未归档')
    expect(ranking.findAll('tbody tr')[0].findAll('td')[1].findAll('a')).toHaveLength(2)
    await wrapper.get('a[data-board-id="industry:power"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ date: '2026-12-01', version: 'r2', board_id: 'industry:power' })
    expect(getSectorRotation).toHaveBeenCalledWith({ date: '2026-12-01', version: 'r2', board_id: 'industry:power', group: 'industry', window: 5 })
    expect(wrapper.get('[aria-label="成分贡献与证据"]').text()).toContain('0.08 个百分点')
    expect(wrapper.find('[aria-labelledby="sector-momentum-heading"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('领先卡展示连续上榜和近期次数，详情区分落榜与待核验的交易日', async () => {
    const row = { ...snapshot.rows![0], momentum: {
      rank_threshold: 10, consecutive_days: 2, streak_is_lower_bound: true, appearances: 7, observed_sessions: 12,
      lookback_sessions: 15, rank_change: 3, since: '2026-11-30',
    } }
    vi.mocked(getSectorRotation).mockImplementation(async query => ({ code: 200, data: {
      ...snapshot, rows: [query.board_id ? { ...row, momentum_history: [
        { trade_date: '2026-11-26', rank: null, status: 'outside' },
        { trade_date: '2026-11-27', rank: null, status: 'unavailable' },
        { trade_date: '2026-11-30', rank: 4, status: 'ranked' },
        { trade_date: '2026-12-01', rank: 1, status: 'ranked' },
      ] } : row],
    } }))
    const { wrapper } = await open()
    const card = wrapper.get('.rotation-leader')
    expect(card.text()).toContain('至少连续 2 日进前 10')
    expect(card.text()).toContain('近 15 个交易日上榜 7 次')
    await card.trigger('click')
    await flushPromises()

    const panel = wrapper.get('[aria-labelledby="sector-momentum-heading"]')
    expect(panel.text()).toContain('连续上榜')
    expect(panel.text()).toContain('已核验 12 / 15 个交易日')
    expect(panel.text()).toContain('上升 3 位')
    expect(panel.text()).not.toContain('自 2026-11-30')
    expect(panel.findAll('li').map(item => item.text())).toEqual([
      '2026-11-26未进前 10', '2026-11-27待核验', '2026-11-30第 4 名', '2026-12-01第 1 名',
    ])
    wrapper.unmount()
  })

  it('打开历史深链，切换窗口时保留日期和版本，缺档状态保持所请求日期', async () => {
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: {
      ...snapshot, status: 'unavailable', trade_date: '2026-11-27', version: 'r4', rows: [], reason: '所选日期没有轮动归档',
    } })
    const { wrapper, router } = await open('/sector-rotation?date=2026-11-27&window=20&version=r4')

    expect(getSectorRotation).toHaveBeenCalledWith({ date: '2026-11-27', window: 20, version: 'r4', group: 'industry' })
    expect(wrapper.text()).toContain('所选日期没有轮动归档')
    expect(wrapper.find('table[aria-label="行业轮动榜单"]').exists()).toBe(false)
    await wrapper.get('#rotation-window').setValue('1')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ date: '2026-11-27', window: '1', version: 'r4' })
    expect(getSectorRotation).toHaveBeenLastCalledWith({ date: '2026-11-27', version: 'r4', group: 'industry', window: 1 })
    expect(getSectorRotationMatrix).toHaveBeenLastCalledWith({ date: '2026-11-27', version: 'r4', group: 'industry', window: 1, direction: 'up' })
    wrapper.unmount()
  })

  it('历史格子锁定列日期与版本，切换显示值后保留对比范围和所选板块', async () => {
    vi.mocked(getSectorRotation).mockImplementation(async query => ({ code: 200, data: {
      ...snapshot, trade_date: query.date || snapshot.trade_date, version: query.version || snapshot.version,
    } }))
    const { wrapper, router } = await open()
    const historicalLink = wrapper.get('a[href*="board_id=industry:health"]')
    expect(historicalLink.text()).toContain('-0.40%')
    expect(historicalLink.text()).toContain('至少连涨 2 日')

    await historicalLink.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({
      date: '2026-11-30', version: 'r7', board_id: 'industry:health', anchor_date: '2026-12-01', anchor_version: 'r2',
    })
    expect(getSectorRotation).toHaveBeenCalledWith({ date: '2026-11-30', version: 'r7', board_id: 'industry:health', group: 'industry', window: 5 })
    expect(getSectorRotationMatrix).toHaveBeenLastCalledWith({ date: '2026-12-01', version: 'r2', group: 'industry', window: 5, direction: 'up' })
    const calls = vi.mocked(getSectorRotationMatrix).mock.calls.length
    await wrapper.get('#rotation-measure').setValue('excess')
    await flushPromises()
    expect(wrapper.get('a[href*="board_id=industry:health"]').text()).toContain('-1.10 个百分点')
    expect(wrapper.get('a[href*="board_id=industry:health"]').text()).toContain('至少连涨 2 日')
    expect(getSectorRotationMatrix).toHaveBeenCalledTimes(calls)
    wrapper.unmount()
  })

  it('切到跌幅靠前保留历史锚点，首屏和矩阵使用真实的下跌名次', async () => {
    const positive = snapshot.rows![0]
    const negative = { ...positive, board_id: 'industry:chem', name: '化工', rank: 53, return_pct: -4, excess_pp: 1 }
    const cells = [
      { ...negative, rank: 1, rise_streak: 0, rise_streak_is_lower_bound: false,
        fall_streak: 3, fall_streak_is_lower_bound: true },
      { ...negative, board_id: 'industry:travel', name: '旅游', rank: 2, return_pct: -3,
        rise_streak: 2, rise_streak_is_lower_bound: false, fall_streak: 0, fall_streak_is_lower_bound: false },
    ]
    vi.mocked(getSectorRotation).mockImplementation(async query => ({ code: 200, data: {
      ...snapshot, trade_date: query.date || snapshot.trade_date, version: query.version || snapshot.version,
      rows: query.board_id ? [query.board_id === negative.board_id ? negative : positive] : [positive, negative],
    } }))
    vi.mocked(getSectorRotationMatrix).mockImplementation(async query => ({ code: 200, data: { direction: query.direction, columns: query.direction === 'down' ? [
      { date: '2026-12-01', status: 'ready', version: 'r2', rows: cells },
      { date: '2026-11-30', status: 'ready', version: 'r7', reason: '当日无已核验的下跌板块', rows: [] },
    ] : [] } }))
    const { wrapper, router } = await open('/sector-rotation?group=industry&window=5&date=2026-11-30&version=r7&board_id=industry:power&anchor_date=2026-12-01&anchor_version=r2')
    const originalBoardRequests = vi.mocked(getSectorRotation).mock.calls.length
    await wrapper.get('#rotation-direction').setValue('down')
    await flushPromises()

    expect(router.currentRoute.value.query).toMatchObject({ direction: 'down', group: 'industry', window: '5',
      date: '2026-11-30', version: 'r7', board_id: 'industry:power', anchor_date: '2026-12-01', anchor_version: 'r2' })
    expect(getSectorRotationMatrix).toHaveBeenLastCalledWith({ date: '2026-12-01', version: 'r2', group: 'industry', window: 5, direction: 'down' })
    expect(getSectorRotation).toHaveBeenCalledTimes(originalBoardRequests)
    const leaders = wrapper.findAll('.rotation-leader')
    expect(leaders).toHaveLength(2)
    expect(leaders[0].text()).toContain('跌幅第 1 名化工')
    expect(leaders[1].text()).toContain('跌幅第 2 名旅游')
    const ranking = wrapper.get('[aria-label="近 5 个交易日排名"]')
    expect(ranking.text()).toContain('至少连跌 3 日')
    expect(ranking.text()).toContain('连涨 2 日')
    expect(ranking.text()).toContain('当日无已核验的下跌板块')
    await wrapper.get('#rotation-measure').setValue('excess')
    await flushPromises()
    expect(wrapper.text()).toContain('按区间实际跌幅排列')
    expect(ranking.get('a[href*="board_id=industry:chem"]').text()).toContain('+1.00 个百分点')

    await leaders[0].trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ direction: 'down', board_id: 'industry:chem', date: '2026-12-01', version: 'r2' })
    const formal = wrapper.get('table[aria-label="板块详情指标"]')
    expect(formal.text()).toContain('正式排名')
    expect(formal.text()).toContain('53')
    wrapper.unmount()
  })

  it('详情仍在读取时切换方向会继续取得该板块的详情', async () => {
    let rejectPrevious!: (reason: Error) => void
    let detailRequests = 0
    vi.mocked(getSectorRotation).mockImplementation(async query => {
      if (query.board_id && ++detailRequests === 1) {
        return new Promise((_, reject) => { rejectPrevious = reject })
      }
      return { code: 200, data: snapshot }
    })
    vi.mocked(getSectorRotationMatrix).mockImplementation(async query => ({ code: 200, data: { direction: query.direction, columns: [] } }))
    const { wrapper } = await open('/sector-rotation?date=2026-12-01&version=r2&board_id=industry:power')
    expect(wrapper.text()).toContain('正在读取板块详情')
    await wrapper.get('#rotation-direction').setValue('down')
    await flushPromises()
    rejectPrevious(new Error('旧请求已经取消'))
    await flushPromises()

    expect(detailRequests).toBe(2)
    expect(wrapper.text()).not.toContain('旧请求已经取消')
    expect(wrapper.get('table[aria-label="板块详情指标"]').text()).toContain('电力设备')
    wrapper.unmount()
  })

  it('接口仍返回旧矩阵时提示跌幅榜未就绪', async () => {
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: snapshot })
    const { wrapper } = await open('/sector-rotation?direction=down')
    expect(wrapper.get('[role="alert"]').text()).toBe('跌幅榜接口尚未就绪')
    expect(wrapper.find('table[aria-label="交易日排行矩阵"]').exists()).toBe(false)
    expect(wrapper.find('.rotation-leader').exists()).toBe(false)
    wrapper.unmount()
  })

  it('资金模式独立读取排行和历史修订，并能在当日明细里核对零值', async () => {
    const positive = { ...snapshot.rows![0], net_inflow_cny: 125_000_000 }
    const negative = { ...positive, board_id: 'industry:chem', name: '化工', net_inflow_cny: -300_000_000 }
    const neutral = { ...positive, board_id: 'industry:neutral', name: '零净额板块', net_inflow_cny: 0,
      fund_flow_days: [{ trade_date: '2026-11-30', net_inflow_cny: 0 }, { trade_date: '2026-12-01', net_inflow_cny: null }] }
    vi.mocked(getSectorRotation).mockImplementation(async query => ({ code: 200, data: {
      ...snapshot, trade_date: query.date || snapshot.trade_date,
      version: query.version ?? (query.metric === 'fund_flow' ? 'fund-r2' : 'r2'),
      ...(query.metric === 'fund_flow' ? {
        metric: 'fund_flow' as const, coverage: { ranked_count: 1, observed_board_count: 3, board_count: 4, source: '东方财富', scope: '供应商行业分类' },
        rows: query.board_id ? [query.board_id === neutral.board_id ? neutral : negative] : [positive, neutral, negative],
      } : {}),
    } }))
    vi.mocked(getSectorRotationMatrix).mockImplementation(async query => ({ code: 200, data: {
      direction: query.direction, metric: query.metric, columns: query.metric === 'fund_flow' ? [
        { date: '2026-12-01', status: 'ready', version: 'fund-r2', rows: [{ ...(query.direction === 'down' ? negative : positive),
          rank: 1, rise_streak: 2, rise_streak_is_lower_bound: false }] },
        { date: '2026-11-30', status: 'partial', version: 'fund-r1', rows: query.direction === 'down'
          ? [{ ...negative, rank: 1, rise_streak: null, rise_streak_is_lower_bound: false }] : [] },
      ] : [],
    } }))
    const { wrapper, router } = await open('/sector-rotation?group=industry&window=3&date=2026-11-30&version=r7&board_id=industry:power&anchor_date=2026-12-01&anchor_version=r2')
    await wrapper.get('#rotation-measure').setValue('fund_flow')
    await flushPromises()

    expect(router.currentRoute.value.query).toMatchObject({ measure: 'fund_flow', date: '2026-11-30', anchor_date: '2026-12-01' })
    expect(router.currentRoute.value.query).not.toHaveProperty('version')
    expect(router.currentRoute.value.query).not.toHaveProperty('anchor_version')
    expect(router.currentRoute.value.query).not.toHaveProperty('board_id')
    expect(getSectorRotationMatrix).toHaveBeenLastCalledWith({ metric: 'fund_flow', date: '2026-12-01', version: 'fund-r2',
      comparison_version: 'r2', direction: 'up', group: 'industry', window: 3 })
    expect(wrapper.get('.rotation-leader').text()).toContain('+1.25 亿元')
    expect(wrapper.get('#rotation-direction').text()).toContain('净流出靠前')
    expect(wrapper.text()).toContain('供应商行业分类')
    expect(wrapper.text()).toContain('东方财富')
    expect(wrapper.text()).toContain('3 / 4')
    expect(wrapper.text()).toContain('连涨 2 日')

    await wrapper.get('#rotation-direction').setValue('down')
    await flushPromises()
    expect(wrapper.get('.rotation-leader').text()).toContain('-3.00 亿元')
    expect(getSectorRotation).toHaveBeenLastCalledWith({ metric: 'fund_flow', direction: 'down', date: '2026-12-01',
      comparison_version: 'r2', group: 'industry', window: 3 })

    await wrapper.get('a[href*="version=fund-r1"]').trigger('click')
    await flushPromises()
    expect(getSectorRotation).toHaveBeenLastCalledWith({ metric: 'fund_flow', board_id: 'industry:chem', date: '2026-11-30', version: 'fund-r1', group: 'industry', window: 3 })
    expect(router.currentRoute.value.query).toMatchObject({ measure: 'fund_flow', direction: 'down', anchor_date: '2026-12-01', anchor_version: 'fund-r2' })
    const detail = wrapper.get('table[aria-label="板块资金详情"]')
    expect(detail.text()).toContain('-3.00 亿元')
    expect(detail.text()).not.toContain('正式排名')

    await wrapper.findAll('a').find(link => link.text() === '返回行业榜单')!.trigger('click')
    await flushPromises()
    await wrapper.get('a[data-board-id="industry:neutral"]').trigger('click')
    await flushPromises()
    const daily = wrapper.get('[aria-label="逐日资金净额"]')
    expect(daily.text()).toContain('0 元')
    expect(daily.text()).toContain('缺失')
    wrapper.unmount()
  })

  it('资金接口没有回显资金指标时，不展示价格榜', async () => {
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: snapshot })
    const { wrapper } = await open('/sector-rotation?measure=fund_flow')
    expect(wrapper.get('[role="alert"]').text()).toBe('资金排行接口尚未就绪')
    expect(wrapper.find('.rotation-leader').exists()).toBe(false)
    expect(wrapper.find('table[aria-label="交易日排行矩阵"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('切换重点概念保留对比日，重新读取各日概念归档和真实成交额', async () => {
    const conceptRow = { ...snapshot.rows![0], board_id: 'concept-BK0989', name: '储能', breadth_pct: null,
      valid_count: null, candidate_count: null, amount: 38000000000, amount_vs_avg5_pct: 9,
      breadth_reason: '缺少该交易日成分快照', concentration_pct: null,
      valid_bar_count: 11, candidate_bar_count: 11, evidence: { board_code: 'BK0989',
        windows: { 10: { dates: ['2026-11-30'], members: [], index_closes: { '2026-11-30': '2010.5' } } } } }
    vi.mocked(getSectorRotation).mockImplementation(async query => ({ code: 200, data: {
      ...snapshot, trade_date: query.date || snapshot.trade_date, version: query.version ?? '117.2-r9',
      group: query.group ?? 'industry', window: query.window ?? null, rows: query.group === 'concept' ? [conceptRow] : snapshot.rows,
    } }))
    const matrixRow = { ...conceptRow, rank: 1, rise_streak: null, rise_streak_is_lower_bound: false }
    vi.mocked(getSectorRotationMatrix).mockImplementation(async query => ({ code: 200, data: { columns: query.group === 'concept' ? [
      { date: '2026-12-01', status: 'ready', version: '117.2-r9', rows: [matrixRow] },
      { date: '2026-11-30', status: 'partial', version: '117.2-r8', rows: [matrixRow] },
    ] : [] } }))
    const { wrapper, router } = await open('/sector-rotation?board_id=industry:health&date=2026-11-30&version=r7&anchor_date=2026-12-01&anchor_version=r2')
    await wrapper.get('#rotation-group').setValue('concept')
    await flushPromises()
    await wrapper.get('#rotation-window').setValue('10')
    await flushPromises()

    expect(router.currentRoute.value.query).toEqual({ group: 'concept', date: '2026-12-01', window: '10' })
    expect(getSectorRotationMatrix).toHaveBeenLastCalledWith({ date: '2026-12-01', version: '117.2-r9', group: 'concept', window: 10, direction: 'up' })
    expect(wrapper.text()).toContain('领先概念')
    expect(wrapper.text()).toContain('380.00 亿元')
    expect(wrapper.text()).toContain('+9.00%')
    expect(wrapper.text()).not.toContain('全市场占比')
    expect(wrapper.text()).not.toContain('0 / 0')
    expect(wrapper.get('a[href*="version=117.2-r8"]').text()).not.toContain('连涨')
    await wrapper.get('a[href*="version=117.2-r8"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ group: 'concept', date: '2026-11-30', version: '117.2-r8',
      anchor_date: '2026-12-01', anchor_version: '117.2-r9', window: '10', board_id: 'concept-BK0989' })
    expect(wrapper.text()).toContain('缺少该交易日成分快照')
    expect(wrapper.text()).toContain('概念指数收盘覆盖 11 / 11 个交易日')
    expect(wrapper.text()).toContain('2010.5 点')
    expect(wrapper.get('a[href*="dataset=sector_rotation"]').attributes('href')).toContain('group=concept')
    wrapper.unmount()
  })

  it('旧版本切换到新窗口时清除旧版本并保留板块和日期', async () => {
    vi.mocked(getSectorRotation).mockImplementation(async query => ({ code: 200, data: {
      ...snapshot, trade_date: query.date || snapshot.trade_date, window: query.window ?? null, version: query.version ?? '117.2-r8',
    } }))
    const { wrapper, router } = await open('/sector-rotation?date=2026-11-30&version=117.1-r5&board_id=industry:health&anchor_date=2026-12-01&anchor_version=117.1-r7')
    await wrapper.get('#rotation-window').setValue('3')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({ date: '2026-11-30', board_id: 'industry:health', anchor_date: '2026-12-01', window: '3' })
    expect(router.currentRoute.value.query).not.toHaveProperty('version')
    expect(router.currentRoute.value.query).not.toHaveProperty('anchor_version')
    expect(wrapper.text()).toContain('旧归档没有这个窗口')
    wrapper.unmount()
  })

  it('概念单日详情按有来源的成分涨跌幅排序并展示成交额与行情时点', async () => {
    const row = { ...snapshot.rows![0], board_id: 'concept-BK0989', name: '储能', momentum: {
      rank_threshold: 3, consecutive_days: 1, streak_is_lower_bound: false, appearances: 1, observed_sessions: 15,
      lookback_sessions: 15, rank_change: null, since: '2026-12-01',
    }, momentum_history: [{ trade_date: '2026-11-30', rank: 5, status: 'outside' as const }], evidence: {
      windows: { 1: { dates: ['2026-11-30', '2026-12-01'], members: [
        { code: '000001.SZ', change_pct: 1, amount: 1e8, as_of: '2026-12-01T15:00:00+08:00' },
        { code: '000002.SZ', change_pct: 2, amount: 2e8, as_of: '2026-12-01T15:00:00+08:00' },
      ] } },
    } }
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: {
      ...snapshot, group: 'concept', window: 1, rows: [row],
    } })
    const { wrapper } = await open('/sector-rotation?group=concept&date=2026-12-01&board_id=concept-BK0989&version=r2&window=1')
    const table = wrapper.get('table[aria-label="概念成分收盘行情"]')
    expect(table.findAll('thead th').map(item => item.text())).toEqual(['证券', '当日涨跌幅', '成交额', '行情时点（北京时间）'])
    expect(table.findAll('tbody tr')[0].findAll('th,td').map(item => item.text())).toEqual(['000002.SZ', '+2.00%', '2.00 亿元', '2026-12-01 15:00:00'])
    const momentum = wrapper.get('[aria-labelledby="sector-momentum-heading"]')
    expect(momentum.text()).toContain('连续 1 日进前 3')
    expect(momentum.text()).toContain('自 2026-12-01')
    expect(momentum.text()).toContain('第 5 名 · 未进前 3')
    wrapper.unmount()
  })

  it('区分连接失败和同日缺采，切换观察点保留日期并读取固定轨迹', async () => {
    vi.mocked(getSectorRotation).mockRejectedValue(new Error('连接中断'))
    const { wrapper, router } = await open()

    expect(wrapper.get('[role="alert"]').text()).toContain('连接中断')
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: {
      ...snapshot, mode: 'intraday', status: 'unavailable', reason: '该观察点没有采样归档', slot: '09:40',
      previous_valid_slot: '09:35', slots: [{ slot: '09:35', status: 'ready' }, { slot: '09:40', status: 'missing' }], rows: [],
    } })
    await router.push('/sector-rotation?mode=intraday&date=2026-12-01&slot=09:40')
    await flushPromises()
    expect(wrapper.text()).toContain('该观察点没有采样归档')
    const previous = wrapper.findAll('a').find(link => link.text().includes('前一有效观察'))!
    expect(decodeURIComponent(previous.attributes('href')!)).toContain('slot=09:35')
    expect(getSectorRotationMatrix).not.toHaveBeenCalled()
    vi.mocked(getSectorRotation).mockResolvedValue({ code: 200, data: {
      ...snapshot, mode: 'intraday', slot: '09:35', rows: [{ ...snapshot.rows![0], evidence_link: '/sector-rotation?slot=09%3A35' }],
      trajectory: [{ slot: '09:35', return_pct: 5, excess_pp: 2.7, rank: 1, as_of: null }],
    } })
    await router.push('/sector-rotation?mode=intraday&date=2026-12-01&slot=09:35&board_id=industry:power')
    await flushPromises()
    expect(wrapper.get('table[aria-label="板块盘中轨迹"]').text()).toContain('09:35')
    expect(wrapper.get('table[aria-label="盘中板块观察"]').text()).toContain('电力设备')
    wrapper.unmount()
  })
})
