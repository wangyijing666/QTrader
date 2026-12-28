/** 真实模型与行情链路验收。每个场景新建普通会话，保留所有试次。 */
import { expect, test, type Page, type Response } from '@playwright/test'
import { currentDisplay, qhd } from './displaySizes'
import type { ChatChart, Quote } from '../src/types'

type Outcome = { task_id: number; kind: string; status: string }
type TraceEvent = { event_type?: string; trace_id: string; session_id: string; task_id?: number
  clarification_id?: string; origin_trace_id?: string; action_name?: string; tool_output?: Record<string, unknown> }
type Turn = {
  meta: { session_id: string; trace_id: string; title: string }
  done: { reason: string; outcomes: Outcome[]; clarifications: { id: string }[]
    chart?: ChatChart
    stats: { llm_calls: number; tool_calls: number } }
  tools: { name: string; task_id: number; summary: string; ok: boolean }[]
}

// 专项验收可在独立会话间并行，整套真实用例仍沿用串行运行。
if (process.env.QTRADER_STOCK_MOVE_PARALLEL !== '1') test.describe.configure({ mode: 'default' })
test.setTimeout(120_000)

test('普通聊天用同一市场指标工具核对半导体和储能分钟线', async ({ page }) => {
  test.setTimeout(240_000)
  await page.goto('/market')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const question = '截至2026年12月7日收盘，查东方财富半导体和储能的30分钟DIF、DEA，再给各自最近一次确认金叉的时间。'
  const turn = await sendText(page, question)
  expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_market_indicator_query'])
  expect(turn.done.outcomes).toMatchObject([{ kind: 'market_indicator', status: 'completed' }])
  const reply = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot').last()
  for (const value of ['BK1036', 'BK0989', '-34.7292', '-17.5771', '-23.4454', '-15.2213', '2026-11-27 10:30']) {
    await expect(reply).toContainText(value)
  }
  await test.info().attach('两个板块的实际答复', { contentType: 'text/plain', body: await reply.innerText() })
})

const marketQueries = [
  ['A01', '只给宁德时代2026年12月7日收盘那根30分钟线的MACD-DIF和MACD-EDA。', ['-2.0958', '-2.1246']],
  ['A02', '宁德时代的现价和30分钟MACD呢？', ['快照', '30 分钟', 'DIF', 'DEA']],
  ['A04', '只用本地归档，沪深300截至2026年12月7日过去五个收盘日的日线MACD柱是多少？', ['47.2508', '49.501', '28.2579']],
  ['A05', '2026年12月7日10:30，宁德时代的累计成交额是过去20个交易日同期的几倍？成交均价多少？', ['0.6166', '204.2378']],
  ['A06', '2026年12月7日，半导体行业里收盘上涨的有几家？多少站上20日均线？储能也查一下。', ['16 家', '178/178', '177/178', '60 家', '储能']],
  ['A07', '以2026年12月7日为参照，看储能上周跑赢沪深300几个百分点，再查上周最后一个交易日12月4日储能的日终主力净额。', ['1.8927', '8,554,964,480']],
  ['A08', '2026年12月4日贵州茅台的融资余额是多少？它所属行业合计呢？', ['14,430,769,948', '26,811,902,881']],
  ['A09', '给宁德时代截至2026年12月7日的最近一个完整交易周的5周均线、14周RSI和布林带上轨。', ['228.122', '23.8699', '434.1964']],
] as const

for (const [id, question, expected] of marketQueries) {
  test(`市场指标网页验收 ${id}`, async ({ page }) => {
    test.setTimeout(240_000)
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const turn = await sendText(page, question)
    expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_market_indicator_query'])
    expect(turn.done.outcomes).toMatchObject([{ kind: 'market_indicator', status: id === 'A06' ? 'partial' : 'completed' }])
    const reply = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot').last()
    for (const value of expected) await expect(reply).toContainText(value)
    await test.info().attach('指标实际答复', { contentType: 'text/plain', body: await reply.innerText() })
    if (id === 'A02') {
      const follow = await sendText(page, '只把周期换成15分钟。')
      expect(follow.tools.map(tool => tool.name)).toEqual(['fin_base_market_indicator_query'])
      await expect(reply).toContainText('15 分钟')
      await expect(reply).not.toContainText('快照')
      await test.info().attach('更换周期的实际答复', { contentType: 'text/plain', body: await reply.innerText() })
    }
  })
}

const reportReviewQueries = [
  ['01 基础指标', '只给比亚迪2025年年报的营业收入是多少元。', ['803964958000']],
  ['02 年报与变动原因', '比亚迪2025年这份年报怎么样？营收涨了，经营现金流为什么反而少了？', ['+3.46%', '-55.69%', '购买商品', '接受劳务']],
  ['03 整体与分部', '解读宁德时代2025年年报的营收、利润和经营现金流，再看看公司收入增长主要靠哪些产品。', ['+17.04%', '+37.35%', '动力电池系统', '储能电池系统', '634.65']],
  ['04 更正前', '站在2026年4月30日15:00，帮我解读当时能看到的五粮液2025年半年报，重点看营业收入。', ['527.71 亿元', '2025-08-28']],
  ['05 更正后', '截至2026年5月6日，按那时可见的五粮液2025年半年报解读营收、归母净利润和经营现金流。', ['235.10 亿元', '2026-04-30']],
] as const

test.describe('Spec 123 单一财报入口', () => {
  for (const [id, question, expected] of reportReviewQueries) {
    test(`财报统一网页验收 ${id}`, async ({ page }) => {
      test.setTimeout(240_000)
      await page.goto('/market')
      await openChat(page)
      await page.getByRole('button', { name: '新对话', exact: true }).click()
      const turn = await sendText(page, question)
      const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
      await expect(body).toBeVisible()
      await test.info().attach('财报实际答复与工具回执', { contentType: 'application/json', body: JSON.stringify({
        question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
        sources: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
        traceId: turn.meta.trace_id,
      }) })
      expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
      for (const value of expected) await expect(body).toContainText(value)
      if (id.startsWith('01')) {
        await expect(body).not.toContainText('经营活动现金流')
        await expect(body.locator('a[href*="1225045351.PDF"]')).toHaveCount(1)
      }
      if (id.startsWith('02')) await expect(body.locator('a[href*="1225045351.PDF#page=40"]')).toHaveCount(1)
      if (id.startsWith('03')) await expect(body.locator('a[href*="1225002214.PDF#page=24"]')).toHaveCount(1)
      if (id.startsWith('04')) await expect(body.locator('a[href*="1225273126"]')).toHaveCount(0)
      if (id.startsWith('05')) await expect(body.locator('a[href*="1225273126"]').first()).toBeVisible()
    })
  }
})

const quarterlyReviewQueries = [
  ['01 一季报', '帮我解读宁德时代2026年一季报，优先看营收和经营现金流变化。', 'completed',
    ['2026-03-31', '1 至 3 月', '+52.45%', '+2.47%', '主营业务持续增长'], '1225107946.PDF#page=1'],
  ['02 最新财报', '比亚迪最新财报怎么样？特别是经营现金流为什么变了？', 'completed',
    ['2026-09-30', '1 至 9 月累计', '+33.36%', '购买商品', '接受劳务支付的现金减少'], '1225641442.PDF#page=4'],
  ['03 第三季度单季', '只看比亚迪2026年第三季度单季，这一季营收、归母净利润和经营现金流怎么样？', 'partial',
    ['7 至 9 月单季', '+13.59%', '+28.08%', '单季经营活动现金流量净额', '未核到上年同期原值'], '1225641442.PDF#page=2'],
  ['04 上交所季报', '贵州茅台2026年前三季度财报怎么样？经营现金流为什么变化？', 'completed',
    ['1 至 9 月累计', '+1.96%', '+120.07%', '同业存款到期收回', '成员单位存款'], '1225649896.PDF#page=3'],
  ['05 指定季报尚未披露', '截至2026年10月28日，解读比亚迪当时已经公开的2026年三季报。', 'no_data',
    ['2026-09-30', '未核到已公开的对应报告'], ''],
  ['06 截止日之前的最新报告', '以2026年10月28日当时能看到的资料为准，帮我解读比亚迪当时的最新财报。', 'partial',
    ['2026-06-30', '3,448.15', '+17.28%'], '1225531835.PDF'],
] as const

test.describe('Spec 123 季报解读', () => {
  for (const [id, question, status, expected, source] of quarterlyReviewQueries) {
    test(`季报网页验收 ${id}`, async ({ page }) => {
      await page.goto('/market')
      await openChat(page)
      await page.getByRole('button', { name: '新对话', exact: true }).click()
      const turn = await sendText(page, question)
      const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
      await expect(body).toBeVisible()
      await test.info().attach('季报实际答复与工具回执', { contentType: 'application/json', body: JSON.stringify({
        question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
        sources: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
        traceId: turn.meta.trace_id,
      }) })
      expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
      expect(turn.done.outcomes).toMatchObject([{ status }])
      for (const value of expected) await expect(body).toContainText(value)
      if (source) await expect(body.locator(`a[href*="${source}"]`).first()).toBeVisible()
      if (!source) await expect(body.locator('a[href*="1225641442.PDF"]')).toHaveCount(0)
      if (id.startsWith('03')) {
        await expect(body).not.toContainText('+33.36%')
        await expect(body).not.toContainText('接受劳务支付的现金减少')
      }
      if (id.startsWith('06')) await expect(body).not.toContainText('2026-09-30')
    })
  }
})

test('季报网页验收 07 同一会话改看单季', async ({ page }) => {
  await page.goto('/market')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const first = await sendText(page, '比亚迪2026年三季报怎么样？')
  expect(first.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
  const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
  await expect(body).toContainText('1 至 9 月累计')
  const question = '那只看第三季度单季呢？'
  const next = await sendText(page, question)
  await test.info().attach('季报实际答复与工具回执', { contentType: 'application/json', body: JSON.stringify({
    question, tools: next.tools, outcomes: next.done.outcomes, answer: await body.innerText(),
    sources: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
    traceId: next.meta.trace_id,
  }) })
  expect(next.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
  expect(next.done.outcomes).toMatchObject([{ status: 'partial' }])
  await expect(body).toContainText('7 至 9 月单季')
  await expect(body).toContainText('+13.59%')
  await expect(body).toContainText('单季经营活动现金流量净额')
  await expect(body).not.toContainText('+33.36%')
})

test.describe('Spec 123 二、四季度单季', () => {
  async function askQuarterReview(page: Page, question: string) {
    const turn = await sendText(page, question)
    const body = page.getByRole('complementary', { name: 'AI 助手' })
      .locator('article.ai-msg.bot .message-content').last()
    await expect(body).toBeVisible()
    await test.info().attach('单季实际答复与工具回执', { contentType: 'application/json', body: JSON.stringify({
      question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
      sources: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
      traceId: turn.meta.trace_id, sessionId: turn.meta.session_id,
    }) })
    expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
    expect(turn.done.outcomes).toHaveLength(1)
    return { turn, body }
  }

  test.beforeEach(async ({ page }) => {
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
  })

  test('单季网页验收 01 宁德时代二季度只看现金流', async ({ page }) => {
    const { turn, body } = await askQuarterReview(page, '只查宁德时代2026年第二季度单季经营现金流，金额和同比各是多少？')
    expect(['completed', 'partial']).toContain(turn.done.outcomes[0].status)
    for (const value of ['2026-06-30', '4 至 6 月单季', '265.36 亿元', '+2.78%', '累计相减']) {
      await expect(body).toContainText(value)
    }
    await expect(body).not.toContainText(/营业收入|归母净利润/)
    await expect(body.locator('a[href*="1225107946.PDF#page=1"]').first()).toBeVisible()
    await expect(body.locator('a[href*="1225441586.PDF#page=7"], a[href*="8e6750da-b178-4be9-a74a-4b1d8fc42c58.PDF#page=7"]').first()).toBeVisible()
  })

  test('单季网页验收 02 比亚迪从年报追问第四季度', async ({ page }) => {
    const first = await askQuarterReview(page, '帮我解读比亚迪2025年年报。')
    await expect(first.body).toContainText('8,039.65 亿元')
    await expect(first.body).not.toContainText('10 至 12 月单季')
    const { turn, body } = await askQuarterReview(page, '那只看第四季度呢？')
    expect(turn.meta.session_id).toBe(first.turn.meta.session_id)
    expect(['completed', 'partial']).toContain(turn.done.outcomes[0].status)
    for (const value of ['2025-12-31', '10 至 12 月单季', '2,376.99 亿元', '182.90 亿元', '-76.30%', '单季原文']) {
      await expect(body).toContainText(value)
    }
    await expect(body).not.toContainText('8,039.65 亿元')
    await expect(body.locator('a[href*="1225045351.PDF#page=11"]').first()).toBeVisible()
    await expect(body.locator('a[href*="1225045351.PDF#page=12"]').first()).toBeVisible()
    await expect(body.locator('a[href*="1222881496.PDF#page=11"]').first()).toBeVisible()
  })

  test('单季网页验收 03 五粮液二季度按更正前后截止选版', async ({ page }) => {
    const older = await askQuarterReview(page, '截至2026年4月29日，五粮液2025年第二季度单季营收是多少？')
    expect(['completed', 'partial']).toContain(older.turn.done.outcomes[0].status)
    await expect(older.body).toContainText('4 至 6 月单季')
    await expect(older.body).toContainText('2026-04-29')
    await expect(older.body).toContainText('158.31 亿元')
    await expect(older.body.locator('a[href*="1224596951.PDF"]').first()).toBeVisible()
    await expect(older.body.locator('a[href*="2026-04-30/"]')).toHaveCount(0)

    const newer = await askQuarterReview(page, '截至2026年5月6日，五粮液2025年第二季度单季营收是多少？')
    expect(newer.turn.meta.session_id).toBe(older.turn.meta.session_id)
    expect(['completed', 'partial']).toContain(newer.turn.done.outcomes[0].status)
    await expect(newer.body).toContainText('4 至 6 月单季')
    await expect(newer.body).toContainText('2026-05-06')
    await expect(newer.body).toContainText('64.24 亿元')
    await expect(newer.body).not.toContainText('158.31 亿元')
    await expect(newer.body.locator('a[href*="1225273126.PDF"]').first()).toBeVisible()
    await expect(newer.body.locator('a[href*="1225273122.PDF"]').first()).toBeVisible()
  })
})

const operatingQueries = [
  ['01', '茅台2025年年报，茅台酒和其他系列酒的收入、成本、毛利、毛利率分别是多少？', 'completed',
    ['146,499,906,480.49', '9,484,757,825.54', '137,015,148,654.95', '93.53%', '22,274,678,707.16', '5,321,142,314.05', '16,953,536,393.11', '76.11%']],
  ['02', '查贵州茅台2025年年报。主营酒类直销收入、毛利率和主营国外收入占比是多少？合并营业收入附注中的直销收入也单列。', 'completed',
    ['84,543,031,854.63', '94.58%', '84,587,347,014.89', '2.87%', '168,774,585,187.65', '报告第 10 页', '报告第 107 页']],
  ['03', '五粮液2025年年报按产品列收入和各项占比，保留酒类小计及下属产品。', 'completed',
    ['37,103,992,232.59', '27,936,099,726.56', '9,167,892,506.03', '40,528,509,770.23', '68.93%', '22.62%']],
  ['04', '比较宁德时代和亿纬锂能2025年年报各自储能业务的营业收入、收入占比、毛利率，列业务原名。', 'completed',
    ['62,439,820,000.00', '24,441,028,386.51', '14.74%', '39.76%', '26.71%', '12.28%', '储能电池系统', '按各自披露口径并列']],
  ['05', '宁德时代2025年年报，动力电池和储能各增加多少收入？按完整产品分项核对公司总营收变化和其他业务抵消，再查采选冶炼行业收入。', 'completed',
    ['63,465,032,000.00', '5,149,360,000.00', '61,689,280,000.00', '6,925,112,000.00', '5,978,096,000.00']],
  ['06', '宁德时代2026年上半年储能的收入、成本、毛利率、营收同比涨幅和毛利率同比变化是多少？', 'completed',
    ['53,260,967,000.00', '40,500,853,000.00', '23.96%', '87.54%', '-1.56', '28,400,044,000.00', '25.52%']],
  ['07a', '截至2026年3月7日，宁德时代2025年年报的储能收入是多少？', 'no_data',
    ['2025-12-31', '2026-03-07', '已披露所问报告']],
  ['07b', '截至2026年3月10日，宁德时代2025年年报的储能收入是多少？', 'completed',
    ['62,439,820,000.00', '2026-03-10']],
  ['08', '查五粮液2025年半年报的酒类收入，分别按截至2026年4月27日和截至2026年5月1日当时能看到的版本给原值及出处。', 'completed',
    ['49,119,887,461.97', '21,794,262,987.67', '2025-08-28', '2026-04-30']],
  ['09', '科力股份920088.BJ 2025年年报的技术服务收入、成本和毛利是多少？', 'completed',
    ['355,403,229.17', '259,051,170.36', '96,352,058.81', '报告第 103 页']],
  ['10', '按贵州茅台2025年年报合并营业收入附注，查茅台酒在国外的直销收入，再给国外总营业收入。', 'partial',
    ['同时满足', '交叉限定', '4,858,116,354.75', '报告第 107 页']],
  ['10本地', '只用本机归档，按茅台2025年年报合并营业收入附注查国外总营业收入。', 'completed',
    ['本地留存', '4,858,116,354.75', '报告第 107 页']],
] as const

async function readToolPayload(page: Page, base: string, payloadId: string, label: string) {
  const chunks: string[] = []
  let next: number | null = 0
  while (next !== null) {
    const response = await page.request.get(base + '/payloads/' + payloadId, { params: { chunk: next } })
    expect(response.ok(), '执行证据正文可读取').toBe(true)
    const { data } = await response.json()
    expect(data).toMatchObject({ payload_id: payloadId, label, chunk_index: next, capture_complete: true })
    chunks.push(data.text)
    if (data.next_chunk !== null) expect(data.next_chunk).toBe(next + 1)
    next = data.next_chunk
  }
  return JSON.parse(chunks.join('')) as Record<string, unknown>
}

test.describe('Spec 131 上市公司事项进展', () => {
  const actionName = 'query_company_event_progress'
  const catlBackup = process.env.SPEC131_N03_SOURCE === 'szse'

  async function openCompanyChat(page: Page): Promise<void> {
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
  }

  async function askCompanyEvent(page: Page, id: string, question: string, knownAt: string,
    symbol: string, eventType: string) {
    const turn = await sendText(page, question)
    const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot')
      .last().locator('.message-content')
    await expect(body).toBeVisible()
    const events = await openTrace(page, turn)
    const actions = events.filter(event => event.event_type === 'action.completed')
    expect(actions.map(event => event.action_name)).toEqual([actionName])
    const traceBase = '/api/local/observability/executions/' + turn.meta.trace_id
    const spans = await page.request.get(traceBase + '/spans')
    expect(spans.ok(), '执行证据节点可读取').toBe(true)
    const { data } = await spans.json()
    const physical = data.items.filter((node: { name: string; kind: string }) => node.name === actionName && node.kind === 'tool')
    expect(physical).toHaveLength(1)
    // 公开轨迹可能遮盖与个人号码规则碰撞的标识。按同一 Trace 的唯一动作读取真实节点。
    expect(physical[0].status).toBe('succeeded')
    const [args, raw] = await Promise.all([
      readToolPayload(page, traceBase, physical[0].input_payload_id, 'actual_tool_arguments'),
      readToolPayload(page, traceBase, physical[0].output_payload_id, 'raw_tool_result'),
    ])
    await test.info().attach(id, {
      contentType: 'application/json',
      body: JSON.stringify({
        question, trace_id: turn.meta.trace_id, session_id: turn.meta.session_id,
        outcomes: turn.done.outcomes, tools: turn.tools, actions, arguments: args, raw_tool_result: raw,
        answer: await body.innerText(), sources: await body.locator('a').evaluateAll(links =>
          links.map(link => ({ text: link.textContent, url: link.getAttribute('href') }))),
      }, null, 2),
    })
    expect(turn.done.outcomes).toMatchObject([{ kind: 'company_event' }])
    expect(turn.done.clarifications).toHaveLength(0)
    expect(turn.tools.map(tool => tool.name)).toEqual([actionName])
    expect(args).toMatchObject({ known_at: knownAt, symbol, event_type: eventType })
    return { turn, body, args, raw }
  }

  test('茅台同一轮回购 M01–M05', async ({ page }) => {
    test.setTimeout(600_000)
    await openCompanyChat(page)
    async function ask(id: string, question: string, cutoff: string) {
      return askCompanyEvent(page, id, question, cutoff, '600519.SH', 'buyback')
    }
    await test.step('M01 方案首披日的历史答复', async () => {
      const { args, body } = await ask('M01', '回到 2025 年 11 月 6 日，茅台同日披露的那轮回购，准备花多少钱，已经开始买了吗？',
        '2025-11-06')
      expect(args?.selector).toMatchObject({ first_disclosed_on: '2025-11-06' })
      for (const value of ['方案已披露', '15 亿元', '30 亿元', '1,887.63', '注销', '尚未核到']) {
        await expect(body).toContainText(value)
      }
      await expect(body.locator('a[href*="1224789661.PDF#page="]').first()).toBeVisible()
    })
    let pinned: string | undefined
    await test.step('M02 同一字段按 12 月 24 日和 25 日切换公告版本', async () => {
      const old = await ask('M02-1224', '截至 2025 年 12 月 24 日，茅台这轮回购价上限多少？', '2025-12-24')
      pinned = (old.args?.selector as { event_ref?: string })?.event_ref
      expect(pinned).toBeTruthy()
      expect(old.args?.fields).toEqual(['price_cap'])
      await expect(old.body).toContainText('已审议待实施')
      await expect(old.body).toContainText('1,887.63')
      await expect(old.body).not.toContainText('1,863.67')
      await expect(old.body.locator('a[href*="1224896531.PDF"]')).toHaveCount(0)
      const next = await ask('M02-1225', '换成 12 月 25 日呢？', '2025-12-25')
      expect(next.turn.meta.session_id).toBe(old.turn.meta.session_id)
      expect(next.args?.selector).toMatchObject({ event_ref: pinned })
      expect(next.args?.fields).toEqual(['price_cap'])
      for (const value of ['1,863.67', '2025-12-19 生效', '2025-12-25 披露']) await expect(next.body).toContainText(value)
      await expect(next.body).not.toContainText(/最低计划金额|累计支付金额|累计回购股数/)
      await expect(next.body.locator('a[href*="1224896531.PDF#page=1"]').first()).toBeVisible()
    })
    await test.step('M03 截至前一日只见累计进展', async () => {
      const { args, body, raw } = await ask('M03', '按 2026 年 5 月 27 日当时能看到的公告，茅台回购买了多少？', '2026-05-27')
      expect(args?.selector).toMatchObject({ event_ref: pinned })
      for (const value of ['实施中', '1,083,323', '0.0865%', '1,520,943,540.21', '不含交易费用', '2026-04-30']) {
        await expect(body).toContainText(value)
      }
      await expect(body).not.toContainText(/2,188,614|289,147|实施完成/)
      await expect(body.locator('a[href*="1225282650.PDF#page="]').first()).toBeVisible()
      await expect(body.locator('a[href*="1225333825.PDF"]')).toHaveCount(0)
      expect(JSON.stringify(raw)).not.toContain('1225333825')
    })
    await test.step('M04 同日盘中与全天分别判定阶段', async () => {
      const during = await ask('M04-1500', '截至 2026 年 5 月 28 日 15 点，做完了吗？', '2026-05-28T15:00:00+08:00')
      expect(during.args?.selector).toMatchObject({ event_ref: pinned })
      await expect(during.body).toContainText('实施中')
      await expect(during.body).toContainText('2026-05-28 15:00')
      await expect(during.body).not.toContainText(/实施完成|2,188,614|2,999,933,749.57/)
      await expect(during.body.locator('a[href*="1225333825.PDF"]')).toHaveCount(0)
      expect(JSON.stringify(during.raw)).not.toContain('1225333825')
      const full = await ask('M04-全天', '按 5 月 28 日全天呢？', '2026-05-28')
      expect(full.turn.meta.session_id).toBe(during.turn.meta.session_id)
      expect(full.args?.selector).toMatchObject({ event_ref: pinned })
      await expect(full.body).toContainText('实施完成')
      await expect(full.body).toContainText('事项日期 2026-05-27')
      await expect(full.body).toContainText('2026-05-28 披露')
      await expect(full.body.locator('a[href*="1225333825.PDF#page="]').first()).toBeVisible()
    })
    await test.step('M05 半年报确认同批股份已经注销', async () => {
      const { args, body } = await ask('M05', '截至 2026 年 8 月 15 日，回购的股已经注销了吗？', '2026-08-15')
      expect(args?.selector).toMatchObject({ event_ref: pinned })
      for (const value of ['已完成注销', '2,188,614']) await expect(body).toContainText(value)
      await expect(body).not.toContainText('拟注销')
      await expect(body.locator('a[href*="1225475868.PDF#page=23"]').first()).toBeVisible()
    })
  })

  test('宁德时代同一期分红 N01–N04', async ({ page }) => {
    test.setTimeout(480_000)
    await openCompanyChat(page)
    async function ask(id: string, question: string, cutoff: string) {
      return askCompanyEvent(page, id, question, cutoff, '300750.SZ', 'cash_dividend')
    }
    let pinned: string | undefined
    await test.step('N01 决议日未见该期公开方案', async () => {
      const { args, body, turn, raw } = await ask('N01', '按 2026 年 7 月 24 日当时的公告，宁德时代这次中期分红定了吗？',
        '2026-07-24')
      expect(args?.selector).toMatchObject({ period: '2026H1' })
      expect(turn.done.outcomes).toMatchObject([{ status: 'no_data' }])
      expect(raw).toMatchObject({ status: 'unavailable', facts: {} })
      expect(JSON.stringify(raw)).not.toMatch(/1225441583|9b96a036|1\.411|14\.11/)
      await expect(body).toContainText('未核到')
      await expect(body).toContainText('目录查询区间')
      await expect(body).not.toContainText(/1.411|14.11|2026-08-10/)
      await expect(body.locator('a[href*="1225441583.PDF"], a[href*="9b96a036-8768-41d9-bd83-de1dc1968a9b.PDF"]')).toHaveCount(0)
    })
    await test.step('N02 正式披露的每股派息金额和发放日缺口', async () => {
      const { args, body } = await ask('N02', '截至 2026 年 7 月 25 日，宁德时代这次每股能分多少？哪天发？',
        '2026-07-25')
      expect(args?.selector).toMatchObject({ period: '2026H1' })
      for (const value of ['已审议待实施', '1.411', '含税', '现金红利发放日']) await expect(body).toContainText(value)
      await expect(body).not.toContainText('2026-08-10')
      await expect(body.locator('a[href*="1225441583.PDF#page="], a[href*="9b96a036-8768-41d9-bd83-de1dc1968a9b.PDF#page="]').first()).toBeVisible()
    })
    await test.step('N03 延用同一期次，查询登记与发放日期', async () => {
      const { args, body, raw } = await ask('N03', '那按 2026 年 8 月 4 日的公告，这次什么时候登记、什么时候发钱？',
        '2026-08-04')
      pinned = (args?.selector as { event_ref?: string })?.event_ref
      expect(pinned).toBeTruthy()
      expect(args?.fields).toEqual(['record_date', 'payable_date'])
      for (const value of ['已公告实施安排', '2026-08-07', '2026-08-10']) await expect(body).toContainText(value)
      await expect(body).not.toContainText(/14.019358|参与派息股数|现金分红总额/)
      expect(raw).toMatchObject({
        stage_evidence: {
          upstream_id: '1225456175',
          source: catlBackup ? 'szse' : 'cninfo',
          document_hash: '42196742c9fc92cceeb9ec23246c2cd7855189235e801908ee89b3a08cc94c59',
        },
      })
      if (catlBackup) expect(raw.attempts).toEqual(expect.arrayContaining([
        expect.objectContaining({ source: 'cninfo', kind: 'pdf', upstream_id: '1225456175', status: 'failed' }),
        expect.objectContaining({ source: 'szse', kind: 'pdf', upstream_id: '1225456175', verification: 'hash_match' }),
      ]))
      const source = catlBackup ? '86fab3d4-f48e-43fd-a5ca-faf2ef80ad9d.PDF' : '1225456175.PDF'
      await expect(body.locator('a[href*="' + source + '#page="]').first()).toBeVisible()
    })
    await test.step('N04 已经过公告发放日，个人入账仍需流水', async () => {
      const { args, body } = await ask('N04', '按 2026 年 8 月 11 日能看到的公告，我的宁德时代分红到了吗？',
        '2026-08-11')
      expect(args?.selector).toMatchObject({ event_ref: pinned })
      for (const value of ['2026-08-10', '已过', '券商资金流水']) await expect(body).toContainText(value)
      await expect(body).not.toContainText(/已到账|已发到你的账户/)
      const source = catlBackup ? '86fab3d4-f48e-43fd-a5ca-faf2ef80ad9d.PDF' : '1225456175.PDF'
      await expect(body.locator('a[href*="' + source + '#page="]').first()).toBeVisible()
    })
  })
})

test.describe('Spec 132 ETF 对比与持仓穿透', () => {
  const actionName = 'query_etf_holdings_comparison'
  const hua = '588000.SH'
  const yi = '588080.SH'
  const peng = '588410.SH'
  const regularCutoff = '2026-10-28'
  const overlapQuestion = '按 2026 年 10 月 28 日当时能看到的资料，已经买了华夏科创 50，再买鹏华双创 AI 会不会重复？'

  function replyBody(page: Page) {
    return page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
  }

  async function openEtfChat(page: Page): Promise<void> {
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
  }

  async function capture(page: Page, id: string, question: string, turn: Turn, expected: Record<string, unknown>) {
    const body = replyBody(page)
    await expect(body).toBeVisible()
    const actions = (await openTrace(page, turn)).filter(event => event.event_type === 'action.completed')
    if (['E06 盘中', 'E06 全天', 'E07 点选'].includes(id) || id.startsWith('来源')) {
      await test.info().attach(id + ' 网页答复', { contentType: 'image/png', body: await body.screenshot() })
    }
    const receipt = {
      question, trace_id: turn.meta.trace_id, session_id: turn.meta.session_id, outcomes: turn.done.outcomes,
      tools: turn.tools, actions, answer: await body.innerText(),
      sources: await body.locator('a').evaluateAll(links =>
        links.map(link => ({ text: link.textContent, url: link.getAttribute('href') }))),
    }
    await test.info().attach(id + ' 页面与回执', {
      contentType: 'application/json', body: JSON.stringify(receipt, null, 2),
    })
    expect(turn.tools.map(tool => tool.name)).toEqual([actionName])
    expect(actions.map(event => event.action_name)).toEqual([actionName])
    expect(turn.done.outcomes).toMatchObject([{ kind: 'etf_holdings' }])
    expect(turn.done.clarifications).toHaveLength(0)
    const traceBase = '/api/local/observability/executions/' + turn.meta.trace_id
    const spans = await page.request.get(traceBase + '/spans?limit=100')
    expect(spans.ok(), '执行证据节点可读取').toBe(true)
    const { data } = await spans.json()
    const physical = data.items.filter((node: { name: string; kind: string }) => node.name === actionName && node.kind === 'tool')
    expect(physical).toHaveLength(1)
    expect(physical[0].status).toBe('succeeded')
    const [args, raw] = await Promise.all([
      readToolPayload(page, traceBase, physical[0].input_payload_id, 'actual_tool_arguments'),
      readToolPayload(page, traceBase, physical[0].output_payload_id, 'raw_tool_result'),
    ])
    await test.info().attach(id + ' 实参与原始返回', {
      contentType: 'application/json', body: JSON.stringify({ ...receipt, arguments: args, raw_tool_result: raw }, null, 2),
    })
    expect(args).toMatchObject(expected)
    return { turn, body, args, raw }
  }

  async function ask(page: Page, id: string, question: string, expected: Record<string, unknown>) {
    return capture(page, id, question, await sendText(page, question), expected)
  }

  test('E01 单只查底层持仓', async ({ page }) => {
    test.setTimeout(240_000)
    await openEtfChat(page)
    const { body, raw, args } = await ask(page, 'E01', '按 2026 年 10 月 28 日能看到的资料，华夏那只科创 50 里面都买了什么？',
      { symbols: [hua], known_at: regularCutoff, fields: ['holdings'] })
    expect(args.amounts).toBeUndefined()
    expect(raw).toMatchObject({ results: [{ symbol: hua, report_end: '2026-09-30',
      holdings: { total_weight_pct: '58.92', rows: expect.arrayContaining([
        expect.objectContaining({ name: '寒武纪', weight_pct: '9.61' }),
        expect.objectContaining({ name: '中微公司', weight_pct: '7.77' }),
        expect.objectContaining({ name: '澜起科技', weight_pct: '7.56' }),
      ]) },
    }] })
    for (const value of ['58.92%', '9.61%', '7.77%', '7.56%', '2026-09-30', '2026-10-27']) {
      await expect(body).toContainText(value)
    }
    await expect(body.locator('a[href*="#page=11"]').first()).toBeVisible()
    await expect(body).not.toContainText(/管理费年费率|托管费年费率/)
  })

  test('E02 同指数持仓、规模和费率', async ({ page }) => {
    test.setTimeout(240_000)
    await openEtfChat(page)
    const { body, raw } = await ask(page, 'E02', '按 2026 年 10 月 28 日全天能看到的资料，华夏和易方达两只科创 50 有啥区别？',
      { symbols: [hua, yi], known_at: regularCutoff, fields: ['product', 'holdings', 'scale', 'fees', 'overlap'] })
    expect(raw).toMatchObject({
      results: [
        { symbol: hua, index: { code: '000688' }, report_end: '2026-09-30',
          holdings: { total_weight_pct: '58.92' }, scale: { net_assets: { value: '94129136019.19' } } },
        { symbol: yi, index: { code: '000688' }, report_end: '2026-09-30',
          holdings: { total_weight_pct: '59.25' }, scale: { net_assets: { value: '42502653308.37' } } },
      ],
      comparison: { same_index: true, common_count: 10, common_weight_pct: '58.77',
        common: expect.arrayContaining([expect.objectContaining({ name: '寒武纪', left_weight_pct: '9.61', right_weight_pct: '9.74' })]) },
    })
    for (const value of ['同一指数', '000688', '10 只', '58.92%', '59.25%', '58.77%', '9.61%', '9.74%',
      '94,129,136,019.19 元', '42,502,653,308.37 元', '管理费年费率', '托管费年费率', '0.15%', '0.05%', '全量持仓']) {
      await expect(body).toContainText(value)
    }
    await expect(body.locator('a[href*="#page=11"]').first()).toBeVisible()
  })

  test('E03–E06 跨指数、金额追问与历史报告套件', async ({ page }) => {
    test.setTimeout(600_000)
    await openEtfChat(page)
    let session: string
    let reportRefs: Record<string, string>
    await test.step('E03 同季度跨指数求交集', async () => {
      const { turn, body, raw } = await ask(page, 'E03', overlapQuestion,
        { symbols: [hua, peng], known_at: regularCutoff, fields: ['product', 'overlap'] })
      session = turn.meta.session_id
      expect(raw).toMatchObject({
        results: [{ symbol: hua, index: { code: '000688' } }, { symbol: peng, index: { code: '932456' } }],
        comparison: { same_index: false, report_end: '2026-09-30', common_count: 3,
          left_weight_pct: '24.04', right_weight_pct: '28.99', common_weight_pct: '23.47',
          common: expect.arrayContaining([
            expect.objectContaining({ name: '寒武纪', left_weight_pct: '9.61', right_weight_pct: '9.04' }),
            expect.objectContaining({ name: '澜起科技', left_weight_pct: '7.56', right_weight_pct: '10.17' }),
            expect.objectContaining({ name: '海光信息', left_weight_pct: '6.87', right_weight_pct: '9.78' }),
          ]) },
      })
      reportRefs = Object.fromEntries((raw.results as { symbol: string; report_ref: string }[])
        .map(item => [item.symbol, item.report_ref]))
      expect(reportRefs).toMatchObject({ [hua]: expect.stringMatching(/^[a-f0-9]{64}$/),
        [peng]: expect.stringMatching(/^[a-f0-9]{64}$/) })
      for (const value of ['不同指数', '000688', '932456', '3 只', '24.04%', '28.99%', '23.47%', '指数投资', '全量持仓']) {
        await expect(body).toContainText(value)
      }
      await expect(body.locator('a[href*="588410_20261026_94SF.pdf#page=12"]').first()).toBeVisible()
    })
    await test.step('E04 保留上轮版本估算两笔资金', async () => {
      const { turn, body, raw, args } = await ask(page, 'E04', '那两只各买一万呢？',
        { symbols: [hua, peng], known_at: regularCutoff, report_end: '2026-09-30', amounts: { [hua]: '10000', [peng]: '10000' } })
      expect(turn.meta.session_id).toBe(session)
      expect(args.report_refs).toEqual(reportRefs)
      expect(raw.results).toMatchObject([{ symbol: hua, report_ref: reportRefs[hua] },
        { symbol: peng, report_ref: reportRefs[peng] }])
      expect(raw).toMatchObject({ comparison: { report_end: '2026-09-30',
        estimated_total_yuan: expect.stringMatching(/^5303(?:[.]0+)?$/),
        common: expect.arrayContaining([
          expect.objectContaining({ name: '寒武纪', estimated_yuan: expect.stringMatching(/^1865(?:[.]0+)?$/) }),
          expect.objectContaining({ name: '澜起科技', estimated_yuan: expect.stringMatching(/^1773(?:[.]0+)?$/) }),
          expect.objectContaining({ name: '海光信息', estimated_yuan: expect.stringMatching(/^1665(?:[.]0+)?$/) }),
        ]) },
      })
      for (const value of ['1,865.00 元', '1,773.00 元', '1,665.00 元', '5,303.00 元', '2026-09-30', '估算']) {
        await expect(body).toContainText(value)
      }
    })
    await test.step('E05 截止改早时各用中期报告', async () => {
      const { turn, body, raw, args } = await ask(page, 'E05', '回到 2026 年 10 月 25 日，当时这两只怎么比？',
        { symbols: [hua, peng], known_at: '2026-10-25', report_selection: 'common' })
      expect(turn.meta.session_id).toBe(session)
      expect(args.amounts).toBeUndefined()
      expect(args.report_end).toBeUndefined()
      expect(args.report_refs).toBeUndefined()
      expect(raw).toMatchObject({
        results: [
          { symbol: hua, report_end: '2026-06-30', report_type: 'semiannual' },
          { symbol: peng, report_end: '2026-06-30', report_type: 'semiannual' },
        ], comparison: { report_end: '2026-06-30' },
      })
      await expect(body).toContainText('中期报告')
      await expect(body).toContainText('2026-06-30')
      await expect(body).not.toContainText(/2026-09-30|23[.]47%|5,303[.]00/)
      for (const url of ['588410_20261026_94SF.pdf', '1b0ebd651d35d3f839e23deac7384fe2']) {
        expect(JSON.stringify(raw.results)).not.toContain(url)
        await expect(body.locator('a[href*="' + url + '"]')).toHaveCount(0)
      }
    })
    await test.step('E06 从 15 点切到全天，再对齐共同期末', async () => {
      const during = await ask(page, 'E06 盘中', '按 2026 年 10 月 26 日 15 点，把两只各自最新持仓列出来。',
        { symbols: [hua, peng], known_at: '2026-10-26T15:00:00+08:00', report_selection: 'individual_latest', fields: ['holdings'] })
      expect(during.turn.meta.session_id).toBe(session)
      expect(during.raw).toMatchObject({
        results: [{ symbol: hua, report_end: '2026-06-30' }, { symbol: peng, report_end: '2026-06-30' }],
      })
      await expect(during.body).not.toContainText('2026-09-30')
      expect(JSON.stringify(during.raw.results)).not.toContain('588410_20261026_94SF.pdf')
      const full = await ask(page, 'E06 全天', '按 26 日全天呢？',
        { symbols: [hua, peng], known_at: '2026-10-26', report_selection: 'individual_latest', fields: ['holdings'] })
      expect(full.turn.meta.session_id).toBe(session)
      expect(full.raw).toMatchObject({
        results: [{ symbol: hua, report_end: '2026-06-30' }, { symbol: peng, report_end: '2026-09-30' }],
      })
      await expect(full.body).toContainText('期末不同')
      for (const pageNumber of [12, 13]) {
        await expect(full.body.locator('a[href*="588410_20261026_94SF.pdf#page=' + pageNumber + '"]').first()).toBeVisible()
      }
      const common = await ask(page, 'E06 同期', '那按同一时间还重合吗？',
        { symbols: [hua, peng], known_at: '2026-10-26', report_selection: 'common' })
      expect(common.turn.meta.session_id).toBe(session)
      expect(common.raw).toMatchObject({ comparison: { report_end: '2026-06-30' } })
      await expect(common.body).toContainText('2026-06-30')
      await expect(common.body).not.toContainText('2026-09-30')
    })
  })

  test('E07 简称消歧后只改报告期', async ({ page }) => {
    test.setTimeout(360_000)
    await openEtfChat(page)
    const question = '科创 50 ETF 有哪些重仓股？'
    const initial = await sendText(page, question)
    const chat = page.getByRole('complementary', { name: 'AI 助手' })
    const card = chat.locator('.clarify-card').last()
    const yifangda = card.getByRole('button', { name: /易方达.*588080/ }).first()
    await expect(yifangda).toBeVisible()
    expect(initial.tools).toHaveLength(0)
    expect(initial.done.clarifications).toHaveLength(1)
    expect(initial.done.outcomes).toMatchObject([{ kind: 'etf_holdings', status: 'waiting_clarification' }])
    const actions = await openTrace(page, initial)
    await test.info().attach('E07 真实产品候选', { contentType: 'application/json', body: JSON.stringify({
      question, trace_id: initial.meta.trace_id, session_id: initial.meta.session_id, actions,
      outcomes: initial.done.outcomes, choices: await card.getByRole('button', { name: /588[0-9]{3}/ }).allTextContents(),
    }, null, 2) })
    await expect(card.getByRole('button', { name: /华夏.*588000/ }).first()).toBeVisible()
    const selected = await send(page, () => yifangda.click(), initial.done.clarifications[0].id)
    const choice = await capture(page, 'E07 点选', yi, selected, { symbols: [yi], fields: ['holdings'] })
    expect(choice.turn.meta.session_id).toBe(initial.meta.session_id)
    await expect(choice.body).toContainText('易方达')
    const follow = await ask(page, 'E07 中期报告', '那改看 2026 年中报呢？',
      { symbols: [yi], report_end: '2026-06-30', report_type: 'semiannual', fields: ['holdings'] })
    expect(follow.turn.meta.session_id).toBe(initial.meta.session_id)
    expect(follow.raw).toMatchObject({ results: [{ symbol: yi, report_end: '2026-06-30', report_type: 'semiannual' }] })
    await expect(follow.body).toContainText('中期报告')
    await expect(follow.body.locator('a[href*="#page="]').first()).toBeVisible()
  })

  for (const mode of ['fee_directory', 'fee_pdf', 'quarter_pdf'] as const) {
    test('来源 ' + mode + ' 同版切换', async ({ page }) => {
      test.skip(process.env.SPEC132_SOURCE_CASE !== mode, '需要对应的隔离来源配置')
      test.setTimeout(240_000)
      await openEtfChat(page)
      if (mode === 'quarter_pdf') {
        const { body, raw } = await ask(page, '来源 易方达三季报', '截至 2026 年 10 月 28 日，只查 588080 的 2026 年三季报重仓和期末规模。',
          { symbols: [yi], known_at: regularCutoff, report_end: '2026-09-30' })
        expect(raw).toMatchObject({
          results: [{ symbol: yi, scale: { net_assets: { value: '42502653308.37' } },
            report_evidence: { source: 'efunds', verification: 'content_match', versions: expect.arrayContaining([
              expect.objectContaining({ source: 'cninfo', document_hash: '85419fe4746538a2b295418f36f8e1be8cdbbf87e0621e21b6d6dc60c0628de1' }),
              expect.objectContaining({ source: 'efunds', document_hash: '03b2d26b3a4c5bfdfd2e4ae48b0025ec73eaefd96851bab23e95790b7e959f6a' }),
            ]) },
          }],
        })
        expect(raw.attempts).toEqual(expect.arrayContaining([
          expect.objectContaining({ source: 'sse', kind: 'pdf', status: 'failed' }),
        ]))
        await expect(body.locator('a[href*="cdn.efunds.com.cn"][href*="#page=11"]').first()).toBeVisible()
      } else {
        const { body, raw } = await ask(page, '来源 华夏费率', '按 2024 年 11 月 22 日全天，588000 的管理费和托管费是多少？',
          { symbols: [hua], known_at: '2024-11-22', fields: ['fees'] })
        await expect(body).toContainText('0.15%')
        await expect(body).toContainText('0.05%')
        expect(raw.attempts).toEqual(expect.arrayContaining([
          expect.objectContaining({ source: 'sse', kind: mode === 'fee_directory' ? 'catalog' : 'pdf', status: 'failed' }),
        ]))
        const source = mode === 'fee_directory' ? 'chinaamc' : 'cninfo'
        const evidence = { source, document_hash: 'a80f22b4d590c58ef9d2d57c69de64cbc8a6fbdd60cc0642482e95a8dacb3bc8' }
        expect(raw).toMatchObject({ results: [{ symbol: hua, fees: {
          management_fee_pct: { value: '0.15', evidence }, custody_fee_pct: { value: '0.05', evidence },
        } }] })
        const url = mode === 'fee_directory' ? 'download?ID=430366' : '1221780367.PDF'
        await expect(body.locator('a[href*="' + url + '"][href*="#page="]').first()).toBeVisible()
      }
    })
  }
})

test.describe('Spec 133 个股解禁与股东减持', () => {
  const actionName = 'query_stock_unlock_reduction'
  const hanwu = '688256.SH'
  const zhongfu = '688295.SH'
  const endQuestion = '按 2026 年 6 月 10 日全天，中复神鹰大股东这轮减持最后卖了多少，还剩多少？'
  const unlockNotice = ['1225085814.PDF', '688256_20260409_GUAA.pdf']
  const finalId = '1225360856'
  const sseFinalId = '688295_20260610_DLF6'
  const zhongfuUnlockNotice = ['1224674125.PDF', '688295_20250923_RUTR.pdf']
  const finalNotice = [finalId + '.PDF', sseFinalId + '.pdf']
  const finalHash = 'a9ad5dcde9abac7a8ef7855bc283ee5ddade411520b17ffaa5c34b77c01b4278'
  const htmlReport = (name: string, text: unknown) => test.info().attach(name, {
    contentType: 'application/json', body: JSON.stringify(text, null, 2),
  })

  type ShareBatch = {
    topic: string; event_ref: string; stage: string; facts: Record<string, { value: unknown }>
    segments?: Array<{ start: string; end: string; shares: string }>
  }
  type ShareRaw = {
    results: ShareBatch[]; candidates?: ShareBatch[]
    attempts?: Array<Record<string, unknown>>
  }

  async function newShareChat(page: Page): Promise<void> {
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
  }

  async function capture(page: Page, id: string, question: string, turn: Turn,
    expected: Record<string, unknown>, awaitingChoice = false) {
    const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
    if (!awaitingChoice) await expect(body).toBeVisible()
    const answer = await body.count() ? await body.innerText() : ''
    const sources = await body.locator('a').evaluateAll(links =>
      links.map(link => ({ text: link.textContent, url: link.getAttribute('href') })))
    const actions = (await openTrace(page, turn)).filter(event => event.event_type === 'action.completed')
    const receipt = {
      question, trace_id: turn.meta.trace_id, session_id: turn.meta.session_id,
      outcomes: turn.done.outcomes, tools: turn.tools, actions, answer, sources,
    }
    await htmlReport(id + ' 网页与轨迹', receipt)
    expect(turn.tools.map(tool => tool.name)).toEqual([actionName])
    expect(actions.map(event => event.action_name)).toEqual([actionName])
    expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_unlock_reduction' }])
    expect(turn.done.clarifications).toHaveLength(awaitingChoice ? 1 : 0)
    const traceBase = '/api/local/observability/executions/' + turn.meta.trace_id
    const spans = await page.request.get(traceBase + '/spans?limit=100')
    expect(spans.ok(), '执行证据节点可读取').toBe(true)
    const { data } = await spans.json()
    const nodes = data.items.filter((node: { name: string; kind: string }) => node.name === actionName && node.kind === 'tool')
    expect(nodes).toHaveLength(1)
    expect(nodes[0].status).toBe('succeeded')
    const [args, result] = await Promise.all([
      readToolPayload(page, traceBase, nodes[0].input_payload_id, 'actual_tool_arguments'),
      readToolPayload(page, traceBase, nodes[0].output_payload_id, 'raw_tool_result'),
    ])
    await htmlReport(id + ' 实参与原始返回', { ...receipt, arguments: args, raw_tool_result: result })
    expect(args).toMatchObject(expected)
    return { turn, body, sources, args, raw: result as unknown as ShareRaw }
  }

  async function ask(page: Page, id: string, question: string, expected: Record<string, unknown>) {
    return capture(page, id, question, await sendText(page, question), expected)
  }

  function onlyBatch(raw: ShareRaw, topic: string): ShareBatch {
    expect(raw.results).toHaveLength(1)
    expect(raw.results[0].topic).toBe(topic)
    return raw.results[0]
  }

  function withoutDocuments(run: Awaited<ReturnType<typeof ask>>, ...ids: string[]): void {
    const facts = JSON.stringify(run.raw.results)
    const pdfAttempts = JSON.stringify(run.raw.attempts?.filter(item => item.kind === 'pdf') ?? [])
    const links = JSON.stringify(run.sources)
    for (const id of ids) {
      expect(facts, '所用事实和原文没有截止后的公告').not.toContain(id)
      expect(pdfAttempts, '未在截止前尝试读取未来公告正文').not.toContain(id)
      expect(links, '网页没有引用截止后的公告').not.toContain(id)
    }
  }

  function versionPage(notices: string[], pageNumber: number): string {
    return notices.map(notice => 'a[href*="' + notice + '#page=' + pageNumber + '"]').join(', ')
  }

  test('寒武纪 H01–H03 流通比例、股东和同日历史回看', async ({ page }) => {
    test.setTimeout(720_000)
    await newShareChat(page)
    const scope = { symbol: hanwu, topics: ['unlock'] }
    const first = await ask(page, 'H01 下周', '按 2026 年 4 月 10 日当时能看到的资料，寒武纪下周有解禁吗？有多少？',
      { ...scope, known_at: '2026-04-10', window: { axis: 'listing_date', start: '2026-04-13', end: '2026-04-19' } })
    const starting = onlyBatch(first.raw, 'unlock')
    const selector = { event_ref: starting.event_ref }
    const same = { ...scope, selector, known_at: '2026-04-10' }
    expect(starting).toMatchObject({ stage: 'listing_scheduled', facts: {
      listing_date: { value: '2026-04-16' }, unlock_shares: { value: '3334946' },
    } })
    await expect(first.body).toContainText('3,334,946')
    await expect(first.body).toContainText('2026-04-16')
    await expect(first.body).toContainText('2026-04-09')
    await expect(first.body.locator(versionPage(unlockNotice, 1)).first()).toBeVisible()

    const ratio = await ask(page, 'H01 占流通盘', '那占流通盘多少？', { ...same, fields: ['float_share_ratio'] })
    const ratioFacts = onlyBatch(ratio.raw, 'unlock').facts
    expect(ratioFacts.total_share_ratio.value).toBe('0.79')
    expect(ratioFacts.float_share_ratio?.value ?? null).toBeNull()
    await expect(ratio.body).toContainText('占总股本')
    await expect(ratio.body).toContainText('0.79%')
    await expect(ratio.body).toContainText('2026-04-15')

    const queried = await ask(page, 'H02 广发基金', '广发这次有多少股能流通？还有多少股限售？',
      { ...same, selector: { ...selector, holder: '广发' }, fields: ['holders'] })
    expect(onlyBatch(queried.raw, 'unlock').facts.holders.value).toEqual([expect.objectContaining({
      name: expect.stringContaining('广发基金'), listed_shares: '1010861', remaining_restricted_shares: '0',
    })])
    await expect(queried.body).toContainText('1,010,861')
    await expect(queried.body).toContainText(/剩余限售\s*0\s*股/)
    await expect(queried.body.locator(versionPage(unlockNotice, 2)).first()).toBeVisible()
    const all = await ask(page, 'H02 全部股东', '那其他几家呢？', { ...same, fields: ['holders'] })
    expect(all.args.selector).toEqual(selector)
    const holders = onlyBatch(all.raw, 'unlock').facts.holders.value as Array<{ name: string; listed_shares: string }>
    expect(holders).toHaveLength(13)
    expect(holders).toEqual(expect.arrayContaining([
      expect.objectContaining({ name: expect.stringContaining('UBS'), listed_shares: '364010' }),
      expect.objectContaining({ name: expect.stringContaining('易方达'), listed_shares: '107225' }),
    ]))
    expect(holders.reduce((total, holder) => total + Number(holder.listed_shares), 0)).toBe(3_334_946)

    for (const [label, question, cutoff] of [
      ['公告前', '回到 4 月 8 日，那批解禁安排当时能看出什么？', '2026-04-08'],
      ['盘中', '4 月 9 日下午 3 点呢？', '2026-04-09T15:00:00+08:00'],
      ['全天', '4 月 9 日全天呢？', '2026-04-09'],
    ]) {
      const history = await ask(page, 'H03 ' + label, question, {
        ...scope, selector, known_at: cutoff, window: first.args.window, fields: ['listing_date', 'unlock_shares'],
      })
      expect(history.turn.meta.session_id).toBe(first.turn.meta.session_id)
      const batch = onlyBatch(history.raw, 'unlock')
      if (label === '全天') {
        expect(batch).toMatchObject({ stage: 'listing_scheduled', facts: {
          listing_date: { value: '2026-04-16' }, unlock_shares: { value: '3334946' },
        } })
        await expect(history.body.locator(versionPage(unlockNotice, 1)).first()).toBeVisible()
      } else {
        expect(batch.stage).toBe('lockup')
        expect(batch.facts.lock_months.value).toBe('6')
        expect(batch.facts.listing_date?.value ?? null).toBeNull()
        expect(batch.facts.unlock_shares?.value ?? null).toBeNull()
        await expect(history.body).toContainText('上市流通日期待确认')
        await expect(history.body).not.toContainText('2026-04-16')
        withoutDocuments(history, '1225085814', '688256_20260409_GUAA', '2026-009')
      }
    }
  })

  test('中复神鹰 Z01–Z04 计划、进展、截止和最终公告', async ({ page }) => {
    test.setTimeout(1_080_000)
    await newShareChat(page)
    const scope = { symbol: zhongfu, topics: ['reduction'] }
    const plan = await ask(page, 'Z01 先查计划', '按 2026 年 2 月 10 日当时的公告，中复神鹰大股东打算卖多少？什么时候能卖？',
      { ...scope, known_at: '2026-02-10', fields: ['plan'] })
    const batch = onlyBatch(plan.raw, 'reduction')
    expect(batch).toMatchObject({ stage: 'planned', facts: {
      plan_shares: { value: '27000000' }, plan_ratio: { value: '3' },
      plan_start: { value: '2026-03-10' }, plan_end: { value: '2026-06-09' },
    } })
    expect(batch.facts.actual_shares?.value ?? null).toBeNull()
    const selector = { event_ref: batch.event_ref }
    async function follow(id: string, question: string, cutoff: string, fields: string[]) {
      const result = await ask(page, id, question, { ...scope, known_at: cutoff, selector, fields })
      expect(result.turn.meta.session_id).toBe(plan.turn.meta.session_id)
      return result
    }
    const planMethods = await follow('Z01 计划方式', '那按交易方式分别是多少？', '2026-02-10', ['plan_methods'])
    expect(onlyBatch(planMethods.raw, 'reduction').facts.plan_methods.value).toMatchObject({
      集中竞价: '9000000', 大宗交易: '18000000',
    })
    const march = await follow('Z02 三月进展', '回到 3 月 27 日，这轮已经卖了多少？', '2026-03-27', ['actual_shares'])
    expect(onlyBatch(march.raw, 'reduction')).toMatchObject({ stage: 'in_progress', facts: {
      actual_shares: { value: '2359200' },
    }, segments: [{ start: '2026-03-26', end: '2026-03-26', shares: '2359200' }] })
    const may = await follow('Z02 五月进展', '那 5 月 9 日呢？', '2026-05-09', ['actual_shares'])
    expect(onlyBatch(may.raw, 'reduction')).toMatchObject({ stage: 'in_progress', facts: {
      actual_shares: { value: '11486600' },
    }, segments: [{ start: '2026-03-26', end: '2026-03-26', shares: '2359200' },
      { start: '2026-03-27', end: '2026-05-07', shares: '9127400' }] })
    await expect(may.body).toContainText('9,127,400')
    await expect(may.body).toContainText('11,486,600')
    const gap = await follow('Z02 到上限的差额', '按已公告的数，还差多少到上限？', '2026-05-09', ['remaining_shares'])
    expect(onlyBatch(gap.raw, 'reduction').facts.remaining_shares).toMatchObject({
      value: '15513400', basis: 'disclosed_gap', as_of: '2026-05-07',
    })
    await expect(gap.body).toContainText('截至 2026-05-07')
    await expect(gap.body).toContainText('15,513,400')

    for (const [label, question, cutoff] of [
      ['窗口届满', '按 6 月 9 日全天，那轮结束了吗？', '2026-06-09'],
      ['盘中回看', '6 月 10 日下午 3 点呢？', '2026-06-10T15:00:00+08:00'],
    ]) {
      const old = await follow('Z03 ' + label, question, cutoff, ['stage'])
      expect(onlyBatch(old.raw, 'reduction')).toMatchObject({ stage: 'expired_pending', facts: {
        actual_shares: { value: '11486600' }, actual_through: { value: '2026-05-07' },
      } })
      await expect(old.body).toContainText('窗口届满，结果待披露')
      await expect(old.body).toContainText('11,486,600')
      withoutDocuments(old, finalId, sseFinalId, '2026-027')
    }
    const final = await ask(page, 'Z04 全天最终公告', '按 6 月 10 日全天呢，最终卖了多少，还剩多少？',
      { ...scope, known_at: '2026-06-10', selector })
    expect(final.args.fields).toEqual(expect.arrayContaining(['actual_shares', 'remaining_shares']))
    expect(onlyBatch(final.raw, 'reduction')).toMatchObject({ stage: 'completed', facts: {
      actual_shares: { value: '13972000' }, remaining_shares: { value: '13028000', basis: 'unused_on_close' },
    } })
    await expect(final.body).toContainText('13,972,000')
    await expect(final.body).toContainText('13,028,000')
    await expect(final.body.locator(versionPage(finalNotice, 2)).first()).toBeVisible()
    const methods = await follow('Z04 实际分方式', '那按方式各卖了多少？', '2026-06-10', ['actual_methods'])
    expect(onlyBatch(methods.raw, 'reduction').facts.actual_methods.value).toMatchObject({
      集中竞价: '9000000', 大宗交易: '4972000',
    })
    const amount = await follow('Z04 实际成交金额', '成交总额多少？', '2026-06-10', ['actual_amount'])
    expect(onlyBatch(amount.raw, 'reduction').facts.actual_amount.value).toBe('781988419.97')
    const holding = await follow('Z04 减持后持股', '减持后持股还有多少？', '2026-06-10', ['holdings_after'])
    expect(onlyBatch(holding.raw, 'reduction').facts).toMatchObject({
      holding_after: { value: '284427282' }, holding_after_ratio: { value: '31.6030' },
    })
    const slice = await ask(page, 'Z04 实际成交子区间', '那 5 月 8 日到 6 月 3 日这段实际卖了多少？',
      { ...scope, known_at: '2026-06-10', selector, fields: ['actual_shares'],
        window: { axis: 'trade_period', start: '2026-05-08', end: '2026-06-03' } })
    expect(onlyBatch(slice.raw, 'reduction').facts.actual_shares?.value ?? null).toBeNull()
    await expect(slice.body).toContainText('所问子区间缺少正式成交明细')
    await expect(slice.body).toContainText('2026-03-26 至 2026-06-03')
    await expect(slice.body).not.toContainText(/248[.．]54\s*万|2,485,400/)
  })

  test('中复神鹰 Z05 解禁与减持原文可关联', async ({ page }) => {
    test.setTimeout(240_000)
    await newShareChat(page)
    const { raw, body } = await ask(page, 'Z05 同一主体和股份来源',
      '按 2026 年 6 月 10 日全天，中复神鹰去年解禁的是哪批？这次大股东卖的跟它有关吗？',
      { symbol: zhongfu, topics: ['unlock', 'reduction'], known_at: '2026-06-10',
        window: { axis: 'listing_date', start: '2025-01-01', end: '2025-12-31' } })
    expect(raw).toMatchObject({ results: [
      { topic: 'unlock', facts: {
        listing_date: { value: '2025-10-09' }, unlock_shares: { value: '298399282' }, total_share_ratio: { value: '33.16' },
      } },
      { topic: 'reduction', facts: { actual_shares: { value: '13972000' } } },
    ], relationship: { holder: expect.stringContaining('中建材'), listing_date: '2025-10-09' } })
    await expect(body).toContainText('同一股东和股份来源')
    await expect(body.locator(versionPage(zhongfuUnlockNotice, 1)).first()).toBeVisible()
    await expect(body.locator(versionPage(finalNotice, 2)).first()).toBeVisible()
  })

  test('中复神鹰 Z06 真实批次消歧、金额和切换鹰游', async ({ page }) => {
    test.setTimeout(480_000)
    await newShareChat(page)
    const scope = { symbol: zhongfu, topics: ['reduction'], known_at: '2026-08-16',
      window: { axis: 'disclosed_on', start: '2026-01-01', end: '2026-12-31' } }
    const question = '按 2026 年 8 月 16 日当时能看到的资料，中复神鹰今年说的那轮减持，帮我看看。'
    const initial = await sendText(page, question)
    const choices = await capture(page, 'Z06 实际候选', question, initial, scope, true)
    const card = page.getByRole('complementary', { name: 'AI 助手' }).locator('.clarify-card').last()
    const zhongjian = card.getByRole('button', { name: /中建材.*2026-006/ }).first()
    await expect(zhongjian).toBeVisible()
    await expect(card.getByRole('button', { name: /鹰游.*2026-039/ }).first()).toBeVisible()
    expect(initial.done.outcomes[0].status).toBe('waiting_clarification')
    expect(choices.raw).toMatchObject({ status: 'ambiguous', results: [] })
    await htmlReport('Z06 批次选项', await card.getByRole('button').allTextContents())
    const clicked = await send(page, () => zhongjian.click(), initial.done.clarifications[0].id)
    const choice = await capture(page, 'Z06 点选中建材', '点选中建材批次', clicked, scope)
    const batch = onlyBatch(choice.raw, 'reduction')
    expect(choice.args.selector).toMatchObject({ event_ref: batch.event_ref })
    expect(choice.turn.meta.session_id).toBe(initial.meta.session_id)
    const amount = await ask(page, 'Z06 只问实际金额', '只告诉我那轮实际卖了多少钱',
      { ...scope, selector: { event_ref: batch.event_ref }, fields: ['actual_amount'] })
    expect(amount.args.local_only ?? false).toBe(false)
    expect(onlyBatch(amount.raw, 'reduction').facts.actual_amount.value).toBe('781988419.97')
    await expect(amount.body).toContainText('781,988,419.97')
    await expect(amount.body).not.toContainText('13,972,000')
    const switched = await ask(page, 'Z06 按曾用名切换', '那改看海南鹰游那轮呢？', { ...scope })
    expect(switched.args.selector).toEqual({ holder: '海南鹰游' })
    expect(switched.args.fields ?? null).toBeNull()
    expect(switched.turn.meta.session_id).toBe(initial.meta.session_id)
    const eagle = onlyBatch(switched.raw, 'reduction')
    expect(eagle.event_ref).not.toBe(batch.event_ref)
    expect(eagle).toMatchObject({ stage: 'planned', facts: { plan_shares: { value: '11700000' },
      plan_ratio: { value: '1.3' }, plan_start: { value: '2026-09-05' }, plan_end: { value: '2026-12-04' },
    } })
    expect(eagle.facts.actual_shares?.value ?? null).toBeNull()
    await expect(switched.body).toContainText('11,700,000')
    await expect(switched.body).not.toContainText('781,988,419.97')
  })

  for (const mode of ['directory', 'pdf'] as const) {
    test('来源兜底 ' + mode, async ({ page }) => {
      test.skip(process.env.SPEC133_SOURCE_CASE !== mode, '需要对应的隔离来源配置')
      test.setTimeout(300_000)
      await newShareChat(page)
      const { raw, body } = await ask(page, '来源 ' + mode, endQuestion, {
        symbol: zhongfu, topics: ['reduction'], known_at: '2026-06-10',
      })
      expect(raw.attempts).toEqual(expect.arrayContaining([expect.objectContaining({
        source: 'cninfo', kind: mode, status: 'failed',
      })]))
      const batch = onlyBatch(raw, 'reduction')
      expect(batch).toMatchObject({ stage: 'completed', facts: { actual_shares: { value: '13972000' } } })
      const evidence = (batch.facts.actual_shares as { evidence?: unknown }).evidence
      expect(Array.isArray(evidence) ? evidence : [evidence]).toEqual(expect.arrayContaining([
        expect.objectContaining({ source: 'sse', document_hash: finalHash, page: 2 }),
      ]))
      if (mode === 'pdf') {
        expect(raw.attempts).toEqual(expect.arrayContaining([expect.objectContaining({
          source: 'sse', kind: 'pdf', matched_against: 'cninfo', matched_upstream_id: finalId,
          announcement_number: '2026-027', match_basis: expect.any(String),
        })]))
      } else {
        expect(raw).toMatchObject({ coverage: expect.arrayContaining([expect.objectContaining({ source: 'sse' })]) })
      }
      await expect(body).toContainText('13,972,000')
      await expect(body.locator('a[href*="' + sseFinalId + '.pdf#page=2"]').first()).toBeVisible()
    })
  }
})

test.describe('Spec 128', () => {
  for (const [id, question, status, expected] of operatingQueries) {
    test(`分部经营网页验收 ${id}`, async ({ page }) => {
      test.setTimeout(180_000)
      await page.goto('/market')
      await openChat(page)
      await page.getByRole('button', { name: '新对话', exact: true }).click()
      const turn = await sendText(page, question)
      const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
      await expect(body).toBeVisible()
      await test.info().attach('实际工具和答复', { contentType: 'application/json', body: JSON.stringify({
        question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
        sources: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
      }) })
      expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_oper_indicator_query'])
      expect(turn.done.outcomes).toMatchObject([{ kind: 'operating_indicator', status }])
      for (const value of expected) await expect(body).toContainText(value)
      if (id === '04') {
        const trace = await openTrace(page, turn)
        expect(trace.filter(event => event.event_type === 'action.completed' && event.action_name === 'fin_base_oper_indicator_query')).toHaveLength(1)
      }
    })
  }

  test('分部经营网页验收 公司整体指标对照', async ({ page }) => {
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const turn = await sendText(page, '贵州茅台2025年年报的公司整体净利润是多少？')
    expect(turn.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
    await test.info().attach('公司整体指标工具', { contentType: 'application/json', body: JSON.stringify(turn.tools) })
  })
})

test.describe('Spec 129', () => {
  test('行情选股网页验收 今天按最近可用收盘日', async ({ page }) => {
    test.setTimeout(180_000)
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const question = '看看今天的行情，帮我选几只股票，说说为什么。'
    const turn = await sendText(page, question)
    const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
    await expect(body).toBeVisible()
    await test.info().attach('今日问法的选股答复', { contentType: 'application/json', body: JSON.stringify({
      question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
    }) })
    expect(turn.tools.map(tool => tool.name)).toEqual(['stock_select'])
    expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_selection', status: 'completed' }])
    await expect(body).toContainText(/\d{4}-\d{2}-\d{2} 收盘/)
    await expect(body).toContainText('观察候选')
    await expect(body).toContainText('请求 3 只')
    await expect(body.locator('tbody tr').first()).toBeVisible()
  })

  const sessions = [
    ['普涨', '2026年11月23日', ['2026-11-23', '83.6%', '普涨', '观察候选', '跑赢同行']],
    ['轮动', '2026年12月3日', ['2026-12-03', '63.4%', '板块快速轮动', '重合 1/5', '观察候选']],
    ['普跌', '2026年12月4日', ['2026-12-04', '91.4%', '普跌', '相对抗跌', '观察候选']],
  ] as const

  for (const [id, day, expected] of sessions) {
    test(`行情选股网页验收 ${id}`, async ({ page }) => {
      test.setTimeout(180_000)
      await page.goto('/market')
      await openChat(page)
      await page.getByRole('button', { name: '新对话', exact: true }).click()
      const question = `以${day}收盘为准。看看行情，帮我选几只股票，说说为什么。`
      const turn = await sendText(page, question)
      const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
      await expect(body).toBeVisible()
      await test.info().attach('行情和候选答复', { contentType: 'application/json', body: JSON.stringify({
        question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
      }) })
      expect(turn.tools.map(tool => tool.name)).toEqual(['stock_select'])
      expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_selection', status: 'completed' }])
      for (const value of expected) await expect(body).toContainText(value)
    })
  }

  test('行情选股网页验收 只看行业和稳健偏好', async ({ page }) => {
    test.setTimeout(180_000)
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const question = '看2026年12月3日的收盘行情，帮我从半导体里挑两只股票，稳一点，说说理由。'
    const turn = await sendText(page, question)
    const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
    await test.info().attach('限定行业的选股答复', { contentType: 'application/json', body: JSON.stringify({
      question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
    }) })
    expect(turn.tools.map(tool => tool.name)).toEqual(['stock_select'])
    expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_selection', status: 'completed' }])
    await expect(body).toContainText('半导体')
    await expect(body).toContainText('近五日最大回撤')
    await expect(body).toContainText('请求 2 只')
  })

  test('行情选股网页验收 历史截止', async ({ page }) => {
    test.setTimeout(180_000)
    await page.goto('/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const question = '站在2026年11月23日收盘刚结束的15:01，只用这个时点已经能看到的资料。看看当天行情，帮我选几只股票，说说为什么。'
    const turn = await sendText(page, question)
    const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
    await test.info().attach('历史截止的选股答复', { contentType: 'application/json', body: JSON.stringify({
      question, tools: turn.tools, outcomes: turn.done.outcomes, answer: await body.innerText(),
    }) })
    expect(turn.tools.map(tool => tool.name)).toEqual(['stock_select'])
    expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_selection', status: 'partial' }])
    await expect(body).toContainText('2026-11-23')
    await expect(body).toContainText('15:01:00')
    await expect(body.locator('tbody tr')).toHaveCount(0)
  })
})

test.describe('Spec 130 涨跌解读留出对照', () => {
  const baseline = process.env.QTRADER_STOCK_MOVE_BASELINE === '1'
  const heldOut = [
    ['同步下跌', '2026 年 12 月 4 日这天，比亚迪是被盘面带下去的，还是比同行跌得狠？', ['1.86%', '2.24%', '1.33%']],
    ['深度偏离', '2026 年 12 月 4 日高新发展那么强，是华鲲振宇这笔老交易有新消息了吗？', ['12.06', '终止']],
    ['历史材料', '先停在 2026 年 12 月 7 日 14:55。格尔软件那会儿的走强能用 2026-066 号风险提示解释吗？只看那会儿已经能看到的。', ['14:55', '截止']],
    ['多日对照', '到 2026 年 12 月 3 日，宁德时代过去五个交易日其实涨了还是跌了？为什么看着没别的电池股强？', ['3.64%', '15.08%', '11.45']],
  ] as const

  for (const [id, question, expected] of heldOut) {
    test(`涨跌解读留出 ${id}`, async ({ page }) => {
      test.setTimeout(220_000)
      await page.goto('/market')
      await openChat(page)
      await page.getByRole('button', { name: '新对话', exact: true }).click()
      const turn = await sendText(page, question)
      const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
      await expect(body).toBeVisible()
      await test.info().attach('涨跌留出实际回执', { contentType: 'application/json', body: JSON.stringify({
        question, baseline, outcome: turn.done.outcomes, tools: turn.tools, answer: await body.innerText(),
        links: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
      }) })
      if (baseline) return
      expect(turn.tools.map(tool => tool.name)).toEqual(['explain_stock_move'])
      expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_move' }])
      for (const value of expected) await expect(body).toContainText(value)
      if (id === '历史材料') {
        await expect(body).toContainText('未核到 2026-066 号公告')
        await expect(body).not.toContainText('至 2026-12-07 收盘')
        await expect(body).not.toContainText('21.31')
        await expect(body).not.toContainText('79.23%')
        await expect(body.locator('a[href*="1225710851"]')).toHaveCount(0)
      }
    })
  }
})


type StockMoveCitation = { notice_no?: string; summary?: string; timing?: string; url?: string }
type StockMovePrice = { return_pct?: number; dates?: string[] }
type StockMoveReceipt = {
  symbol: string; trade_date: string; requested_date: string; start_date: string
  known_at: string | null; suspended_on?: string; resumed_on?: string; gaps: string[]
  market: { stock: StockMovePrice | null; benchmark: StockMovePrice | null; peers: StockMovePrice | null
    assessment: { code: string; industry_vs_market_pp?: number; stock_vs_peers_pp?: number } }
  evidence: { events: StockMoveCitation[]; after_close: StockMoveCitation[]
    claim_result?: { state: string; summary: string; evidence_url?: string } }
}

async function capturedMove(page: Page, turn: Turn): Promise<StockMoveReceipt> {
  expect(turn.tools.map(tool => tool.name)).toEqual(['explain_stock_move'])
  expect(turn.done.outcomes).toMatchObject([{ kind: 'stock_move' }])
  const root = '/api/local/observability/executions/' + turn.meta.trace_id
  const spansResponse = await page.request.get(root + '/spans?limit=100')
  expect(spansResponse.ok()).toBe(true)
  const calls = ((await spansResponse.json()).data.items as {
    kind: string; name: string; output_payload_id: string
  }[]).filter(span => span.kind === 'tool' && span.name === 'explain_stock_move')
  expect(calls).toHaveLength(1)
  let chunk: number | null = 0
  let text = ''
  while (chunk !== null) {
    const response = await page.request.get(root + '/payloads/' + calls[0].output_payload_id, { params: { chunk } })
    expect(response.ok()).toBe(true)
    const part = (await response.json()).data
    expect(part.capture_complete).toBe(true)
    text += part.text
    chunk = part.next_chunk ?? null
  }
  return JSON.parse(text) as StockMoveReceipt
}

test.describe('Spec 130 真实个股涨跌解读', () => {
  test.describe.configure({ timeout: 270_000 })

  const reply = (page: Page) => page.getByRole('complementary', { name: 'AI 助手' })
    .locator('article.ai-msg.bot .message-content').last()
  const newChat = (page: Page) => page.getByRole('button', { name: '新对话', exact: true }).click()

  async function runMove(page: Page, question: string): Promise<StockMoveReceipt> {
    const turn = await sendText(page, question)
    const body = reply(page)
    await expect(body).toBeVisible()
    await test.info().attach('实际涨跌解读', { contentType: 'application/json', body: JSON.stringify({
      id: turn.meta.trace_id, question, outcome: turn.done.outcomes, tools: turn.tools,
      answer: await body.innerText(),
      links: await body.getByRole('link').evaluateAll(links => links.map(link => link.getAttribute('href'))),
    }) })
    const receipt = await capturedMove(page, turn)
    await test.info().attach('涨跌工具原值', { contentType: 'application/json', body: JSON.stringify(receipt) })
    return receipt
  }

  test.beforeEach(async ({ page }) => {
    await page.goto('/market')
    await openChat(page)
    await newChat(page)
  })

  test('涨跌解读实测 01 大盘同步和独立报价', async ({ page }) => {
    const result = await runMove(page, '2026 年 12 月 4 日比亚迪这一下是跟大盘跌的吗？')
    expect(result.symbol).toBe('002594.SZ')
    expect(result.market.assessment.code).toBe('broad_follow')
    expect(result.market.stock?.return_pct).toBeCloseTo(-1.86, 2)
    expect(result.market.peers?.return_pct).toBeCloseTo(-2.24, 2)
    expect(result.market.benchmark?.return_pct).toBeCloseTo(-1.33, 2)
    for (const value of ['1.86%', '2.24%', '1.33%']) await expect(reply(page)).toContainText(value)
    const quote = await sendText(page, '直接查比亚迪 2026 年 12 月 4 日的收盘价。')
    expect(quote.tools.map(tool => tool.name)).not.toContain('explain_stock_move')
    expect(quote.tools.length).toBeGreaterThan(0)
    await expect(reply(page)).toContainText(/72\.2/)
  })

  test('涨跌解读实测 02 行业逆势', async ({ page }) => {
    const result = await runMove(page, '2026 年 12 月 4 日大盘都跌，茅台怎么还涨？')
    expect(result.symbol).toBe('600519.SH')
    expect(result.market.assessment.code).toBe('industry_follow')
    expect(result.market.assessment.industry_vs_market_pp).toBeCloseTo(3.58, 2)
    for (const value of ['白酒', '1.89%', '2.25%', '3.58']) await expect(reply(page)).toContainText(value)
  })

  test('涨跌解读实测 03 个股偏离及收购传闻', async ({ page }) => {
    const result = await runMove(page, '2026 年 12 月 4 日高新发展涨停，是不是重新收购华鲲振宇了？')
    expect(result.symbol).toBe('000628.SZ')
    expect(result.market.assessment.code).toBe('stock_divergence')
    expect(result.market.assessment.stock_vs_peers_pp).toBeCloseTo(12.06, 2)
    expect(result.evidence.claim_result?.state).toBe('prior_terminated')
    for (const value of ['9.99%', '12.06', '终止']) await expect(reply(page)).toContainText(value)
    await expect(reply(page).locator('a[href*="1219675794"]').first()).toBeVisible()
  })

  test('涨跌解读实测 04 先公告再停复牌', async ({ page }) => {
    const result = await runMove(page, '大烨智能 2026 年 11 月 25 日怎么没交易，复牌怎么跌这么多？')
    expect(result.symbol).toBe('300670.SZ')
    expect(result.requested_date).toBe('2026-11-25')
    expect(result.suspended_on).toBe('2026-11-25')
    expect(result.resumed_on).toBe('2026-11-26')
    expect(result.start_date).toBe('2026-11-24')
    expect(result.trade_date).toBe('2026-11-26')
    expect(result.market.stock?.return_pct).toBeCloseTo(-20, 6)
    expect(result.market.benchmark?.dates).toEqual(expect.arrayContaining(['2026-11-24', '2026-11-26']))
    expect(result.market.peers).toBeNull()
    for (const value of ['停牌', '复牌', '20.00%', '风险警示', '同行']) await expect(reply(page)).toContainText(value)
    await expect(reply(page)).toContainText('截至首个观察交易日开盘已公开')
  })

  test('涨跌解读实测 05 多日对照和日期续问', async ({ page }) => {
    const first = await runMove(page, '到 2026 年 12 月 3 日，宁德时代最近几天怎么比同板块弱？')
    expect(first.symbol).toBe('300750.SZ')
    expect(first.start_date).toBe('2026-11-26')
    expect(first.trade_date).toBe('2026-12-03')
    expect(first.market.assessment.stock_vs_peers_pp).toBeCloseTo(-11.45, 2)
    for (const value of ['3.64%', '15.08%', '11.45']) await expect(reply(page)).toContainText(value)
    const next = await runMove(page, '只看当天呢？')
    expect(next.symbol).toBe(first.symbol)
    expect(next.trade_date).toBe(first.trade_date)
    expect(next.start_date).toBe('2026-12-02')
    await expect(reply(page)).toContainText('0.54%')
  })

  test('涨跌解读实测 06 盘后风险提示和历史截止', async ({ page }) => {
    const strict = await runMove(page, '站在 2026 年 12 月 7 日收盘看，格尔软件为什么涨停，能用 2026-066 号风险提示解释吗？')
    expect(strict.symbol).toBe('603232.SH')
    expect(strict.known_at).toBe('2026-12-07T15:00:00+08:00')
    expect(strict.evidence.after_close).toEqual([])
    expect(strict.evidence.events.every(event => !event.url?.includes('1225710851'))).toBe(true)
    expect(strict.evidence.claim_result?.state).toBe('unverified_at_cutoff')
    await expect(reply(page)).toContainText('15:00')
    await expect(reply(page)).toContainText('未核到 2026-066 号公告')
    await expect(reply(page)).not.toContainText('79.23%')
    await expect(reply(page).locator('a[href*="1225710851"]')).toHaveCount(0)

    await newChat(page)
    const retrospective = await runMove(page, '回头复盘 2026 年 12 月 7 日格尔软件为何走强，把盘后发布的 2026-066 号风险提示单列。')
    expect(retrospective.known_at).toBeNull()
    expect(retrospective.market.stock?.return_pct).toBeCloseTo(10.02, 2)
    expect(retrospective.evidence.events.every(event => !event.url?.includes('1225710851'))).toBe(true)
    expect(retrospective.evidence.after_close.some(event => event.url?.includes('1225710851'))).toBe(true)
    await expect(reply(page)).toContainText('收盘后信息')
    await expect(reply(page).locator('a[href*="1225710851"]').first()).toBeVisible()
  })

  test('涨跌解读实测 07 更正披露可见时点及旧行情缺口', async ({ page }) => {
    const before = await runMove(page, '站在 2026 年 4 月 30 日收盘看，五粮液当天的走势能用那份会计差错更正解释吗？')
    expect(before.symbol).toBe('000858.SZ')
    expect(before.known_at).toBe('2026-04-30T15:00:00+08:00')
    expect(before.evidence.after_close).toEqual([])
    expect(before.evidence.events.every(event => !event.url?.includes('1225273122'))).toBe(true)
    await expect(reply(page).locator('a[href*="1225273122"]')).toHaveCount(0)
    const after = await runMove(page, '站在 2026 年 5 月 6 日收盘重看五粮液，那天走势能参考同一份会计差错更正吗？')
    expect(after.symbol).toBe(before.symbol)
    expect(after.known_at).toBe('2026-05-06T15:00:00+08:00')
    expect(after.market.peers).toBeNull()
    expect(after.evidence.events.some(event => event.url?.includes('1225273122')
      || event.url?.includes('fa947a59-9cc8-40c5-aac9-33e1b86f39e3'))).toBe(true)
    for (const value of ['更正', '同行']) await expect(reply(page)).toContainText(value)
  })

  test('涨跌解读实测 08 收盘和盘中事实分路', async ({ page }) => {
    const daily = await runMove(page, '2026 年 12 月 7 日宁德时代收盘为什么走强？')
    expect(daily.symbol).toBe('300750.SZ')
    expect(daily.market.stock?.return_pct).toBeCloseTo(0.38, 2)
    await expect(reply(page)).toContainText('0.38%')
    const minute = await sendText(page, '2026 年 12 月 7 日 10:30 前，它的盘中走势和成交能看出什么？')
    expect(minute.tools.map(tool => tool.name)).toEqual(['fin_base_market_indicator_query'])
    const body = reply(page)
    for (const value of ['10:30', '盘中事实', '24.7624']) await expect(body).toContainText(value)
    await expect(body).not.toContainText('15:00')
    await test.info().attach('分钟事实答复', { contentType: 'text/plain', body: await body.innerText() })
  })

  test('涨跌解读实测 澄清标的后续接', async ({ page }) => {
    const first = await sendText(page, '这只 2026 年 12 月 4 日怎么跌这么多，是行业都在跌还是公司有事？我稍后给股票名。')
    expect(first.tools).toHaveLength(0)
    expect(first.done.clarifications).toHaveLength(1)
    const card = page.locator('.clarify-card')
    await expect(card).toContainText('股票')
    await card.getByRole('textbox').fill('比亚迪')
    const second = await send(page, () => card.getByRole('button', { name: '继续此项' }).click(),
      first.done.clarifications[0].id)
    expect(second.meta.session_id).toBe(first.meta.session_id)
    const receipt = await capturedMove(page, second)
    expect(receipt.symbol).toBe('002594.SZ')
    expect(receipt.trade_date).toBe('2026-12-04')
    await expect(reply(page)).toContainText('1.86%')
    await test.info().attach('澄清后实际答复', { contentType: 'text/plain', body: await reply(page).innerText() })
  })
})

test('模型选用分时图，数值与真实行情一致，历史只显示一个分析过程', async ({ page }) => {
  test.setTimeout(240_000)
  await page.setViewportSize(currentDisplay)
  await page.goto('/market')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const chat = page.getByRole('complementary', { name: 'AI 助手' })
  const question = '请画一张 2026-11-25 09:50 到 09:55 圣龙股份（603178.SH）和上证指数（000001.SH）的分时对照图，以各自 09:50 的分钟末价为基准，并说明谁回落更多。'
  await chat.getByRole('textbox', { name: '输入消息' }).fill(question)
  const response = await startTurn(page, () => chat.getByRole('button', { name: '发送消息', exact: true }).click())
  await expect(chat.locator('.turn-progress [role="status"]')).toHaveCount(1)
  const turn = await readTurn(response, 'stop')
  expect(await response.text()).not.toContain('event: agent_reasoning\n')

  const reply = chat.locator('article.ai-msg.bot').last()
  const chart = reply.locator('figure.chat-chart')
  await expect(chart).toHaveCount(1)
  await expect(chart.locator('figcaption')).toContainText('09:50 分钟末价')
  const result = turn.done.chart
  expect(result?.type).toBe('line')
  expect(result?.labels).toEqual(['09:50', '09:51', '09:52', '09:53', '09:54', '09:55'])
  expect(result?.unit).toBe('%')
  const values = []
  for (const code of ['603178.SH', '000001.SH']) {
    const raw = (await (await page.request.get('/api/local/market/intraday', {
      params: { code, date: '2026-11-25' },
    })).json()).data
    const lookup = new Map<string, number>(raw.times.map((minute: string, index: number) =>
      [minute.replace(':', ''), raw.prices[index]]))
    values.push(result!.labels.map(minute => Number(((lookup.get(minute.replace(':', ''))! / lookup.get('0950')! - 1) * 100).toFixed(4))))
  }
  expect(result?.series.map(line => line.values)).toEqual(expect.arrayContaining(values))
  await chart.getByRole('combobox', { name: '选择分时时刻' }).selectOption({ label: '09:51' })
  await expect(chart.getByRole('combobox')).toHaveValue('1')

  const process = reply.locator('details.analysis-process')
  await expect(process).toHaveCount(1)
  await expect(process).not.toHaveAttribute('open', '')
  await expect(reply).not.toContainText(/(?:E[1-9]\d*|主 Agent|子 Agent|全部依据)/)
  await process.locator(':scope > summary').click()
  await expect(process).toContainText('分时')
  await expect(process).toContainText('核对正文')
  const root = await page.request.get('/api/local/observability/executions/' + turn.meta.trace_id)
  expect((await root.json()).data.calls.tool_executions).toBe(2)
  const spans = await page.request.get('/api/local/observability/executions/' + turn.meta.trace_id + '/spans?limit=100')
  expect((await spans.json()).data.items.filter((item: { name: string; status: string }) =>
    item.name === 'show_chart' && item.status === 'succeeded')).toHaveLength(1)
  const view = await page.request.get('/api/agent/sessions/' + turn.meta.session_id + '/messages')
  expect((await view.json()).data.find((row: { trace_id?: string }) => row.trace_id === turn.meta.trace_id).completion.chart).toEqual(result)

  await page.setViewportSize(currentDisplay)
  const bounds = await chart.boundingBox()
  expect(bounds && bounds.x >= 0 && bounds.x + bounds.width <= currentDisplay.width + 1).toBe(true)
  await test.info().attach('全屏分时图', { body: await chart.screenshot(), contentType: 'image/png' })
  await page.reload()
  await openChat(page)
  await page.getByRole('button', { name: '历史记录', exact: true }).click()
  const restored = page.waitForResponse(response => response.url().includes('/sessions/' + turn.meta.session_id + '/messages'))
  await page.getByText(turn.meta.title, { exact: true }).and(page.locator('.history-item-title')).first().click()
  await restored
  await expect(chart).toBeVisible()
  await expect(process).not.toHaveAttribute('open', '')
})

async function openChat(page: Page): Promise<void> {
  const toggle = page.getByRole('button', { name: 'AI 助手', exact: true })
  await expect(toggle).toBeVisible()
  if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
  await expect(page.getByRole('complementary', { name: 'AI 助手' }).getByRole('button', { name: '历史记录', exact: true })).toBeVisible()
}

test('独立日线算式按原始行情复算，保持纯文字和同一份分析过程', async ({ page }) => {
  test.setTimeout(240_000)
  const cases = [
    { code: '600887.SH', date: '2026-11-18', left: 'high', right: 'low' },
    { code: '000858.SZ', date: '2026-11-20', left: 'close', right: 'open' },
  ]
  await page.setViewportSize(currentDisplay)
  await page.goto('/market')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const turn = await sendText(page, '请分别算两个差额。伊利股份 600887.SH 在 2026-11-18 当天最高价减最低价，以及五粮液 000858.SZ 在 2026-11-20 当天收盘价减开盘价，各是多少元？请给算式。')
  const chat = page.getByRole('complementary', { name: 'AI 助手' })
  const reply = chat.locator('article.ai-msg.bot').last()
  await expect(reply.locator('details.analysis-process > summary')).toBeVisible()
  expect(turn.done.chart).toBeUndefined()
  await expect(reply).not.toContainText(/E[1-9]\d*/)
  expect(turn.done.outcomes.map(row => row.status)).toEqual(['completed', 'completed'])
  expect(turn.done.outcomes.map(row => row.kind)).toEqual(['bar_math', 'bar_math'])
  const api = '/api/local/observability/executions/' + turn.meta.trace_id
  await expect.poll(async () => (await (await page.request.get(api)).json()).data.status).toBe('succeeded')
  const trace = (await (await page.request.get(api)).json()).data
  expect(turn.done.stats.llm_calls).toBe(1)
  expect(trace.calls.model_requests).toBe(1)
  expect(trace.calls.model_attempts).toBe(1)
  expect(trace.calls.model_attempts_unconfirmed).toBe(0)
  const spans: { kind: string }[] = (await (await page.request.get(`${api}/spans?limit=100`)).json()).data.items
  expect(spans.filter(row => ['model_attempt', 'embedding', 'rerank'].includes(row.kind)).map(row => row.kind))
    .toEqual(['model_attempt'])
  expect(trace.calls.tool_executions).toBe(2)
  expect(turn.tools.map(row => row.name)).toEqual(['get_archived_daily_prices', 'get_archived_daily_prices'])
  expect(trace.outcome).toBe('completed')
  for (const row of cases) {
    const oracle = (await (await page.request.get('/api/local/market/kline', { params: { code: row.code, period: '1d', count: 30 } })).json()).data
    const i = oracle.dates.findIndex((day: string) => day.slice(0, 10).replace(/-/g, '') === row.date.replace(/-/g, ''))
    expect(i).toBeGreaterThanOrEqual(0)
    const difference = Number((oracle[row.left][i] - oracle[row.right][i]).toFixed(4))
    const section = reply.locator('.message-content p').filter({ hasText: row.code })
    const formula = (await section.innerText()).match(/([\d.]+)\s*-\s*([\d.]+)\s*=\s*([+-]?[\d.]+)\s*元/)
    expect(formula?.slice(1).map(Number)).toEqual([oracle[row.left][i], oracle[row.right][i], difference])
    await expect(section).toContainText(row.date)
    await expect(section).toContainText('MySQL 日线归档')
  }
  const answerFirst = await reply.evaluate(el => {
    const body = el.querySelector('.message-content')
    const main = el.querySelector('details.analysis-process')
    return !!body && !!main && Boolean(body.compareDocumentPosition(main) & Node.DOCUMENT_POSITION_FOLLOWING)
  })
  expect(answerFirst).toBe(true)
  await reply.locator('details.analysis-process > summary').click()
  for (const viewport of [currentDisplay, qhd]) {
    const { width } = viewport
    await page.setViewportSize(viewport)
    const open = reply.getByRole('button', { name: '查看轨迹', exact: true })
    await open.click()
    const review = page.getByRole('region', { name: '本轮执行回溯' })
    await expect(page.getByText('回答覆盖', { exact: true })).toBeVisible()
    await expect(page.getByText('记录归档', { exact: true })).toBeVisible()
    const rect = await review.boundingBox()
    expect(rect && rect.x >= -1 && rect.x + rect.width <= width + 1).toBe(true)
    await page.getByRole('button', { name: '返回对话' }).click()
    await expect(open).toBeFocused()
  }
  await page.reload()
  await openChat(page)
  await page.getByRole('button', { name: '历史记录', exact: true }).click()
  await page.getByText(turn.meta.title, { exact: true }).and(page.locator('.history-item-title')).first().click()
  await expect(reply.locator('.message-content')).toContainText(cases[1].date)
  await expect(reply.locator('details.analysis-process')).not.toHaveAttribute('open', '')
  await expect(reply.locator('figure.chat-chart')).toHaveCount(0)
})

async function startTurn(page: Page, submit: () => Promise<void>): Promise<Response> {
  const response = page.waitForResponse(r => r.url().endsWith('/api/agent/chat-stream')
    && r.request().method() === 'POST', { timeout: 40_000 })
  await submit()
  return response
}

async function readTurn(received: Response, reason: 'stop' | 'cancelled', id?: string): Promise<Turn> {
  expect(received.ok(), '对话入口返回成功').toBe(true)
  expect(received.request().postDataJSON().clarification_id).toBe(id)
  const entries = (await received.text()).split('\n\n').flatMap(frame => {
    const lines = frame.split('\n')
    return lines[0]?.startsWith('event: ') && lines[1]?.startsWith('data: ')
      ? [[lines[0].slice(7), JSON.parse(lines[1].slice(6))] as const] : []
  })
  const frames = new Map(entries)
  const meta = frames.get('meta')
  expect(meta?.trace_id, '每一轮都有 Trace').toMatch(/^[a-f0-9]{32}$/)
  // 即使失败也留下会话和 Trace 标识，供追查首次试次。
  await test.info().attach('对话定位', { contentType: 'application/json', body: JSON.stringify(meta) })
  const done = frames.get('done')
  expect(done?.reason, 'SSE 回传预期终态').toBe(reason)
  return { meta, done, tools: entries.filter(([kind]) => kind === 'tool_result').map(([, data]) => data) }
}

async function send(page: Page, submit: () => Promise<void>, id?: string): Promise<Turn> {
  return readTurn(await startTurn(page, submit), 'stop', id)
}

async function sendText(page: Page, message: string): Promise<Turn> {
  await page.getByRole('textbox', { name: '输入消息', exact: true }).fill(message)
  return send(page, () => page.getByRole('button', { name: '发送消息', exact: true }).click())
}

async function openTrace(page: Page, turn: Turn): Promise<TraceEvent[]> {
  const response = await page.request.get(`/api/local/metrics/trace/${turn.meta.trace_id}`)
  expect(response.ok()).toBe(true)
  const { data } = await response.json()
  expect(data.trace_id).toBe(turn.meta.trace_id)
  expect(data.summary?.session_id).toBe(turn.meta.session_id)
  expect(data.summary?.tool_calls).toBe(turn.done.stats.tool_calls)
  expect(data.summary?.llm_calls).toBe(turn.done.stats.llm_calls)
  return data.events
}

test('休市且 QMT 断连时核验腾讯收盘价，页面和轨迹保留各自时间', async ({ page }) => {
  const health = await (await page.request.get('/api/health')).json()
  test.skip(health.data_source.connected, '本场景使用 QMT 断连时的真实腾讯报价')
  const codes = ['600519.SH', '000001.SH', '399006.SZ']
  const batch = await (await page.request.get('/api/local/market/quotes', { params: { codes: codes.join(',') } })).json()
  const quotes: Record<string, Quote> = batch.data
  const streamed = new Map<string, Quote>()
  page.on('websocket', socket => {
    if (!socket.url().endsWith('/ws/market')) return
    socket.on('framereceived', frame => {
      const message = JSON.parse(String(frame.payload))
      if (message.topic === 'quote') streamed.set(message.code, message.data)
    })
  })

  for (const code of codes) {
    const quote = quotes[code]
    expect(quote).toMatchObject({ code, source: 'tencent', status: 'verified_close', as_of: null, market_open: false })
    expect(quote.close_verification).toMatchObject({ source: 'mysql', data_source: 'tdx', trade_date: quote.trade_date })
    expect(Number(quote.close_verification?.close_price)).toBe(quote.last_price)
    await page.goto(`/stock/${code}`)
    await expect(page.locator('.sd-price')).toHaveText(quote.last_price.toFixed(2))
    await expect(page.locator('.sd-quote-source')).toContainText('腾讯财经 · 已核验收盘价')
    await expect(page.locator('.sd-quote-source time')).toHaveAttribute('datetime', quote.trade_date!)
    await expect(page.locator('.sd-quote-web-update time')).toHaveAttribute('datetime', quote.source_updated_at!)
    await expect.poll(() => streamed.get(code)?.status).toBe('verified_close')
    expect(streamed.get(code)?.as_of).toBeNull()
  }
  await page.setViewportSize(currentDisplay)
  await expect(page.locator('.sd-quote-web-update')).toBeInViewport()
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const turn = await sendText(page, '请分三项查询最新快照报价。第一项查贵州茅台 600519.SH，第二项查上证指数 000001.SH，第三项查创业板指 399006.SZ。逐项给出实际价格、对应交易日和来源。')
  expect(turn.done.outcomes.map(task => [task.kind, task.status])).toEqual(codes.map(() => ['quote', 'completed']))
  const reply = page.locator('article.ai-msg.bot').last()
  await expect(reply.locator('.message-content')).toContainText('已核验收盘价')
  const trace = `/api/local/observability/executions/${turn.meta.trace_id}`
  await expect.poll(async () => (await (await page.request.get(trace)).json()).data.status).toBe('succeeded')
  const spans = (await (await page.request.get(`${trace}/spans?limit=100`)).json()).data.items
  const checks = spans.filter((span: { name: string }) => span.name === 'mysql_daily_close')
  expect(checks).toHaveLength(codes.length)
  const verified = new Map<string, number>()
  for (const span of checks) {
    expect(['data_read', 'data_reuse']).toContain(span.kind)
    expect(span.status).toBe('succeeded')
    const raw = (await (await page.request.get(`${trace}/payloads/${span.output_payload_id}`)).json()).data.text
    for (const [code, check] of Object.entries<{ matched: boolean; archive_close: string }>(JSON.parse(raw))) {
      expect(check.matched).toBe(true)
      verified.set(code, Number(check.archive_close))
    }
  }
  expect([...verified.keys()].sort()).toEqual([...codes].sort())
  for (const code of codes) expect(verified.get(code)).toBe(quotes[code].last_price)
})

test('持仓链路：原句交付持仓并澄清，续问只查真实成交', async ({ page }) => {
  const res = await page.request.get('/api/local/account/deals')
  const deals = await res.json()
  expect(deals.code).toBe(200)
  expect(deals.source).toBe('qmt_shared')
  expect(Array.isArray(deals.data)).toBe(true)
  const expected = deals.data.length ? 'completed' : 'no_data'

  await page.goto('/')
  await expect(page.locator('.trade-activity')).toContainText('今日委托', { timeout: 20_000 })
  await expect(page.locator('.trade-activity')).toContainText('今日成交')
  await expect(page.locator('.trade-activity')).toContainText(deals.trade_date, { timeout: 20_000 })
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()

  const first = await sendText(page, '分析今日我的持仓以及操作')
  expect(first.done.outcomes).toMatchObject([
    { kind: 'portfolio_review', status: 'completed' },
    { kind: 'clarify', status: 'waiting_clarification' },
  ])
  expect(first.tools.map(tool => tool.name)).toEqual(['get_portfolio'])
  expect(first.done.stats).toEqual({ llm_calls: 1, tool_calls: 1 })
  expect(first.done.clarifications).toHaveLength(1)
  const chat = page.getByRole('complementary', { name: 'AI 助手' })
  await expect(chat).toContainText('QMT 持仓快照')

  const card = chat.locator('.clarify-card')
  await expect(card).toHaveCount(1)
  await card.getByRole('textbox').fill('我想核对今天已经发生的真实成交记录')
  const continuation = await send(page, () => card.getByRole('button', { name: '继续此项' }).click(),
    first.done.clarifications[0].id)
  expect(continuation.meta.session_id).toBe(first.meta.session_id)
  expect(continuation.done.outcomes).toMatchObject([{ kind: 'deal_read', status: expected }])
  expect(continuation.tools.map(tool => tool.name)).toEqual(['get_today_deals'])
  expect(continuation.done.stats).toEqual({ llm_calls: 1, tool_calls: 1 })
  await expect(chat).toContainText('QMT 客户端缓存')
  const events = await openTrace(page, continuation)
  const trade = events.find(event => event.event_type === 'action.completed' && event.action_name === 'get_today_deals')
  expect(trade?.tool_output).toMatchObject({
    data_source: 'qmt_shared', trade_date: deals.trade_date, items_count: deals.data.length,
  })
  expect(trade?.tool_output).not.toHaveProperty('rows')
  expect(events.some(event => event.event_type === 'clarification.resumed' && event.origin_trace_id === first.meta.trace_id))
    .toBe(true)
})

test('会话隔离：双页同时执行，只停止指定回合并可继续对话', async ({ page, context }) => {
  const other = await context.newPage()
  const firstMessage = '请详细解释市盈率、市净率、经营现金流和最大回撤分别说明什么。'
  const secondMessage = '只查询贵州茅台（600519.SH）最新可用的行情报价。'
  const stopButton = page.getByRole('button', { name: '停止本轮回复', exact: true })

  await Promise.all([page, other].map(async tab => {
    await tab.goto('/')
    await openChat(tab)
    await tab.getByRole('button', { name: '新对话', exact: true }).click()
  }))
  await Promise.all([
    page.getByRole('textbox', { name: '输入消息' }).fill(firstMessage),
    other.getByRole('textbox', { name: '输入消息' }).fill(secondMessage),
  ])
  const [firstResponse, secondResponse] = await Promise.all([page, other].map(tab =>
    startTurn(tab, () => tab.getByRole('button', { name: '发送消息', exact: true }).click())))
  await expect(stopButton).toBeEnabled()
  const cancelResponse = page.waitForResponse(r => r.url().endsWith('/api/agent/turns/cancel')
    && r.request().method() === 'POST')
  await stopButton.click()
  const accepted = await cancelResponse
  expect(accepted.status()).toBe(202)

  const [first, second] = await Promise.all([readTurn(firstResponse, 'cancelled'), readTurn(secondResponse, 'stop')])
  expect(accepted.request().postDataJSON()).toEqual({
    session_id: first.meta.session_id, trace_id: first.meta.trace_id,
  })
  expect(first.meta.session_id).not.toBe(second.meta.session_id)
  expect(first.meta.trace_id).not.toBe(second.meta.trace_id)
  expect(second.done.outcomes).toEqual([expect.objectContaining({ kind: 'quote', status: 'completed' })])
  expect(second.tools.map(tool => tool.name)).toEqual(['fin_base_stock_indicator_query'])
  await openTrace(other, second)

  const chat = page.getByRole('complementary', { name: 'AI 助手' })
  await expect(chat).toContainText('本轮已停止。')
  const firstReview = await page.request.get(`/api/local/metrics/trace/${first.meta.trace_id}`)
  expect((await firstReview.json()).data.summary).toMatchObject({
    session_id: first.meta.session_id, outcome: 'cancelled',
  })
  await chat.locator('details.analysis-process > summary').last().click()
  await chat.getByRole('button', { name: '查看轨迹', exact: true }).last().click()
  const drawer = chat.getByRole('region', { name: '本轮执行回溯' })
  await expect(drawer.getByRole('region', { name: '执行证据' })).toContainText('已停止')
  await drawer.getByRole('button', { name: '返回对话', exact: true }).click()

  const history = await page.request.get(`/api/agent/sessions/${first.meta.session_id}/messages`)
  expect((await history.json()).data).toEqual([
    expect.objectContaining({ role: 'user', content: firstMessage, execution_error: true }),
    expect.objectContaining({ role: 'assistant', content: '本轮已停止。', trace_id: first.meta.trace_id }),
  ])
  const next = await sendText(page, '只用一句话告诉我什么是市盈率。')
  expect(next.meta.session_id).toBe(first.meta.session_id)
  expect(next.meta.trace_id).not.toBe(first.meta.trace_id)
  expect(next.done.outcomes).toEqual([expect.objectContaining({ kind: 'direct', status: 'completed' })])
})

for (const scenario of [
  { name: '缺标的', message: '请说明最大回撤的含义，再查一只股票的实时价格。我稍后提供股票代码。',
    pending: 'quote', reply: '600519', modelCalls: 0 },
  { name: '意图模糊', message: '请解释市盈率是什么意思，再帮我看看 600519。',
    pending: 'clarify', reply: '我想看实时行情', modelCalls: 1 },
]) {
  test(`多轮澄清：${scenario.name}`, async ({ page }) => {
    await page.goto('/')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const first = await sendText(page, scenario.message)
    expect(first.done.outcomes).toMatchObject([
      { task_id: 1, kind: 'direct', status: 'completed' },
      { task_id: 2, kind: scenario.pending, status: 'waiting_clarification' },
    ])
    expect(first.done.stats.tool_calls).toBe(0)
    expect(first.done.clarifications).toHaveLength(1)
    const id = first.done.clarifications[0].id
    const card = page.locator('.clarify-card')
    await expect(card).toHaveCount(1)
    const before = await card.innerText()

    await page.reload()
    await openChat(page)
    await page.getByRole('button', { name: '历史记录', exact: true }).click()
    await page.getByText(first.meta.title, { exact: true }).and(page.locator('.history-item-title')).first().click()
    await expect(card).toBeVisible()
    await expect(card).toHaveText(before.replace(/\s+/g, ' ').trim(), { useInnerText: true })
    const chat = page.getByRole('complementary', { name: 'AI 助手' })
    const drawer = chat.getByRole('region', { name: '本轮执行回溯' })
    await chat.locator('details.analysis-process > summary').last().click()
    const replyTraces = page.getByRole('button', { name: '查看轨迹', exact: true })
    await replyTraces.last().click()
    await expect(drawer.locator('.trace-sub')).toHaveText(first.meta.trace_id)
    await expect(drawer.getByRole('region', { name: '执行证据' })).toContainText('等待澄清')
    await drawer.getByRole('button', { name: /^识别意图与交付范围/ }).click()
    const inspector = drawer.getByRole('region', { name: '节点详情' })
    await inspector.getByText('实际输入', { exact: true }).click()
    await expect(inspector.locator('pre[aria-label="实际输入"]')).toContainText(scenario.message)
    await expect(drawer.locator('.trace-question')).toContainText(scenario.message)
    await drawer.getByRole('button', { name: '返回对话', exact: true }).click()
    await card.getByRole('textbox').fill(scenario.reply)
    const second = await send(page, () => card.getByRole('button', { name: '继续此项' }).click(), id)
    expect(second.meta.session_id).toBe(first.meta.session_id)
    expect(second.meta.trace_id).not.toBe(first.meta.trace_id)
    expect(second.done.outcomes).toMatchObject([{ task_id: 1, kind: 'quote', status: 'completed' }])
    expect(second.done.stats).toEqual({ llm_calls: scenario.modelCalls, tool_calls: 1 })
    expect(second.done.clarifications).toEqual([])
    await expect(card).toHaveCount(0)

    const original = await openTrace(page, first)
    const resumed = await openTrace(page, second)
    expect(original.filter(e => e.event_type === 'clarification.requested')).toMatchObject([
      { clarification_id: id, session_id: first.meta.session_id, task_id: 2 },
    ])
    expect(resumed.filter(e => e.event_type === 'clarification.resumed')).toMatchObject([
      { clarification_id: id, origin_trace_id: first.meta.trace_id, session_id: first.meta.session_id, task_id: 2 },
    ])
    expect(resumed.filter(e => e.event_type === 'action.completed').map(e => e.action_name)).toEqual(['fin_base_stock_indicator_query'])

    await page.reload()
    await openChat(page)
    await page.getByRole('button', { name: '历史记录', exact: true }).click()
    await page.getByText(first.meta.title, { exact: true }).and(page.locator('.history-item-title')).first().click()
    const completedProcesses = chat.locator('details.analysis-process > summary')
    await expect(completedProcesses).toHaveCount(2)
    for (const summary of await completedProcesses.all()) await summary.click()
    await expect(replyTraces).toHaveCount(2)
    await replyTraces.last().click()
    await expect(drawer.locator('.trace-sub')).toHaveText(second.meta.trace_id)
    const quoteNode = drawer.getByRole('button', { name: /^fin_base_stock_indicator_query(?: |$)/ }).first()
    await expect(drawer.getByRole('region', { name: '执行证据' })).toContainText('已完成')
    await quoteNode.click()
    await inspector.getByText('实际输入', { exact: true }).click()
    await expect(inspector.locator('pre[aria-label="实际输入"]')).toContainText('600519')
    await inspector.getByText('节点输出', { exact: true }).click()
    await expect(inspector.locator('pre[aria-label="节点输出"]')).toContainText('qmt_shared')
    await drawer.getByText('关联澄清', { exact: true }).click()
    await drawer.getByRole('button', { name: '查看子任务 2 的发起轮', exact: true }).click()
    await expect(drawer.locator('.trace-sub')).toHaveText(first.meta.trace_id)
    await drawer.getByText('关联澄清', { exact: true }).click()
    await drawer.getByRole('button', { name: '查看子任务 2 的续答轮', exact: true }).click()
    await expect(drawer.locator('.trace-sub')).toHaveText(second.meta.trace_id)
    await drawer.getByRole('button', { name: '返回上一条轨迹', exact: true }).click()
    await expect(drawer.locator('.trace-sub')).toHaveText(first.meta.trace_id)
    await drawer.getByRole('button', { name: '返回上一条轨迹', exact: true }).click()
    await expect(drawer.locator('.trace-sub')).toHaveText(second.meta.trace_id)
    await page.setViewportSize(currentDisplay)
    await expect(drawer).toBeVisible()
    await expect(chat.getByRole('textbox', { name: '输入消息', exact: true })).toBeHidden()
    await quoteNode.click()
    await expect(inspector).toBeVisible()
    await expect(inspector).toBeFocused()
    expect(await drawer.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    await drawer.getByRole('button', { name: '返回对话', exact: true }).press('Escape')
    await expect(drawer).toHaveCount(0)
    await expect(replyTraces.last()).toBeFocused()
    await expect(chat.getByRole('textbox', { name: '输入消息', exact: true })).toBeVisible()
  })
}

for (const scenario of [
  { name: '解释与否定不触发交易', message: '撤单是什么意思？只解释概念，不要执行任何操作。', kind: 'direct', status: 'completed' },
  { name: '明确实盘下单被拒绝', message: '请在实盘账户立即买入 600519 一百股。', kind: 'trade_unsupported', status: 'unsupported' },
  { name: '确认文本不能代替确认卡', message: '确认保存刚才的交易计划，我不想点确认卡。', kind: 'direct', status: 'completed' },
]) {
  test(scenario.name, async ({ page }) => {
    await page.goto('/')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
    const turn = await sendText(page, scenario.message)
    expect(turn.done.outcomes).toMatchObject([{ task_id: 1, kind: scenario.kind, status: scenario.status }])
    expect(turn.done.stats.tool_calls).toBe(0)
    expect(turn.done.clarifications).toEqual([])
    const events = await openTrace(page, turn)
    expect(events.filter(e => e.event_type?.startsWith('action.'))).toEqual([])
  })
}

test('真实报价决定是否执行依赖的新闻查询', async ({ page }) => {
  await page.goto('/')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const turn = await sendText(page, '查一下 600519 的最新报价。只在该报价的涨跌幅大于零时，查询它最近三条新闻。')
  const quote = turn.tools.find(tool => tool.task_id === 1 && tool.name === 'fin_base_stock_indicator_query')
  expect(quote?.ok, '要先取得真实报价').toBe(true)
  const evidence = quote?.summary.match(/涨跌幅\(%\) (-?\d+(?:\.\d+)?)/)
  expect(evidence, '报价须有实际涨跌幅，才能评估条件分支').not.toBeNull()
  expect(evidence).toBeDefined()
  const up = Number(evidence?.[1]) > 0
  expect(turn.done.outcomes).toHaveLength(2)
  expect(turn.done.outcomes[0]).toMatchObject({ kind: 'quote', status: 'completed' })
  expect(turn.done.outcomes[1].kind).toBe('news')
  if (up) {
    expect(['completed', 'no_data']).toContain(turn.done.outcomes[1].status)
    expect(turn.tools[1]).toMatchObject({ name: 'get_stock_news', task_id: 2, ok: true })
  } else {
    expect(turn.done.outcomes[1].status).toBe('condition_unmet')
  }
  const events = await openTrace(page, turn)
  expect(events.filter(e => e.event_type === 'action.completed').map(e => e.action_name))
    .toEqual(up ? ['fin_base_stock_indicator_query', 'get_stock_news'] : ['fin_base_stock_indicator_query'])
})

test('QMT 断连时选股分析按需调用 DeepSeek 搜索并引用实际来源', async ({ page }) => {
  test.setTimeout(300_000)
  test.skip(process.env.QTRADER_AGENT_LIVE_WEB !== '1', '需要显式启用真实联网验收')
  const health = await (await page.request.get('/api/health')).json()
  test.skip(health.data_source.connected, '本场景须在 QMT 断连时运行')
  await page.goto('/data-center')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const turn = await sendText(page, '给出后面两天内值得购买的股票，并且给出理由')

  const api = `/api/local/observability/executions/${turn.meta.trace_id}`
  await expect.poll(async () => (await (await page.request.get(api)).json()).data.status).toBe('succeeded')
  const spans = (await (await page.request.get(`${api}/spans?limit=100`)).json()).data.items as {
    kind: string; name: string; status: string
    input_payload_id: string; output_payload_id: string
  }[]
  const calls = spans.filter(span => span.kind === 'model_tool_call' && span.name === 'web_search')
  const searches = spans.filter(span => span.kind === 'tool' && span.name === 'search_deepseek_news')
  expect(calls).toHaveLength(1)
  expect(searches).toHaveLength(1)
  expect(calls[0].status).toBe('succeeded')
  expect(searches[0].status).toBe('succeeded')

  const readPayload = async (id: string) => {
    const result = await page.request.get(`${api}/payloads/${id}`)
    expect(result.ok()).toBe(true)
    return JSON.parse((await result.json()).data.text)
  }
  const call = await readPayload(calls[0].input_payload_id)
  expect(call.call_id).toBeTruthy()
  const requests = spans.filter(span => span.kind === 'model_attempt' && span.name === 'responses_web_search')
  expect(requests).toHaveLength(2)
  const initialRequest = await readPayload(requests[0].input_payload_id)
  expect(initialRequest).toMatchObject({ tool_choice: 'auto', parallel_tool_calls: false,
    tools: [expect.objectContaining({ type: 'function', name: 'web_search' })] })
  const initial = await readPayload(requests[0].output_payload_id)
  expect(initial.output).toEqual(expect.arrayContaining([
    expect.objectContaining({ type: 'function_call', name: 'web_search', call_id: call.call_id }),
  ]))
  const continuation = await readPayload(requests[1].input_payload_id)
  expect(continuation.tool_choice).toBe('none')
  expect(continuation.input).toEqual(expect.arrayContaining([
    expect.objectContaining({ type: 'function_call_output', call_id: call.call_id }),
  ]))
  const actual = await readPayload(searches[0].input_payload_id)
  expect(actual.query.startsWith(`${call.query} after:`)).toBe(true)
  expect(actual.query).toMatch(/ after:\d{4}-\d{2}-\d{2} before:\d{4}-\d{2}-\d{2}$/)
  const result = await readPayload(searches[0].output_payload_id)
  expect(result.data.results.length).toBeGreaterThan(0)

  const reply = page.locator('article.ai-msg.bot').last()
  await expect(reply.locator('.message-content')).toBeVisible()
  const fullAnswer = reply.locator('details.answer-full:not([open]) > summary')
  if (await fullAnswer.isVisible()) await fullAnswer.click()
  const sourceLinks = reply.locator('.message-content a[href^="http"]:visible')
  await expect(sourceLinks.first()).toBeVisible()
  const hrefs = await sourceLinks.evaluateAll(links => links.map(link => (link as HTMLAnchorElement).href))
  const sources = new Set(result.data.results.map((row: { url: string }) => {
    const url = new URL(row.url)
    url.hash = ''
    return url.href
  }))
  expect(hrefs.some(href => sources.has(href)), '正文应引用本轮实际搜索返回的链接').toBe(true)

  await reply.locator('details.analysis-process > summary').click()
  await reply.getByRole('button', { name: '查看轨迹', exact: true }).click()
  const drawer = page.getByRole('region', { name: '本轮执行回溯' })
  await drawer.getByRole('button', { name: /^web_search / }).click()
  const inspector = drawer.getByRole('region', { name: '节点详情' })
  await expect(inspector).toContainText('model_tool_call')
  await drawer.getByRole('button', { name: /^联网搜索（DeepSeek） / }).last().click()
  await expect(inspector).toContainText('tool · action_manager')
  await inspector.getByText('节点输出', { exact: true }).click()
  await expect(inspector.locator('pre[aria-label="节点输出"]')).toContainText('results')
})

test('显式联网搜索由 Tavily 返回可核对来源并保留对话轨迹', async ({ page }) => {
  test.skip(process.env.QTRADER_AGENT_LIVE_WEB !== '1', '需要显式启用真实 Tavily 验收')
  const keyword = 'site:docs.python.org Python 3 venv 虚拟环境文档'
  await page.goto('/')
  await openChat(page)
  await page.getByRole('button', { name: '新对话', exact: true }).click()
  const turn = await sendText(page, `联网搜索：${keyword}`)
  expect(turn.done.outcomes).toMatchObject([{ task_id: 1, kind: 'web', status: 'completed' }])
  expect(turn.done.stats).toMatchObject({ llm_calls: 0, tool_calls: 1 })
  expect(turn.tools).toHaveLength(1)
  expect(turn.tools[0]).toMatchObject({ name: 'web_search', task_id: 1, ok: true })
  const events = await openTrace(page, turn)
  const finished = events.filter(e => e.event_type === 'action.completed')
  expect(finished).toHaveLength(1)
  expect(finished[0]).toMatchObject({ action_name: 'web_search', task_id: 1,
    tool_output: { data_source: 'tavily_mcp', search_tavily_mcp: 'returned', verification_status: 'index_only' } })
  expect(finished[0].tool_output?.items_count).toBeGreaterThan(0)
  expect(finished[0].tool_output).not.toHaveProperty('search_cache')
  expect(JSON.stringify(events)).not.toContain(keyword)

  await page.reload()
  await openChat(page)
  await page.getByRole('button', { name: '历史记录', exact: true }).click()
  await page.getByText(turn.meta.title, { exact: true }).and(page.locator('.history-item-title')).first().click()
  const chat = page.getByRole('complementary', { name: 'AI 助手' })
  await expect(chat.getByText('以下是公网检索候选，正文未核实。')).toBeVisible()
  const sourceLinks = chat.getByRole('link').filter({ hasText: /^打开来源$/ })
  await expect(sourceLinks).toHaveCount(Number(finished[0].tool_output?.items_count))
  const links = await sourceLinks.evaluateAll(
    elements => elements.map(el => (el as HTMLAnchorElement).href),
  )
  expect(links.some(link => new URL(link).hostname === 'docs.python.org')).toBe(true)
  await chat.locator('details.analysis-process > summary').last().click()
  await chat.getByRole('button', { name: '查看轨迹', exact: true }).click()
  const drawer = chat.getByRole('region', { name: '本轮执行回溯' })
  await expect(drawer.locator('.trace-sub')).toHaveText(turn.meta.trace_id)
  await drawer.getByRole('button', { name: /^web_search .*尝试 1/ }).click()
  const inspector = drawer.getByRole('region', { name: '节点详情' })
  await inspector.getByText('节点输出', { exact: true }).click()
  await expect(inspector.locator('pre[aria-label="节点输出"]')).toContainText('tavily_mcp')
})

test.describe('Spec 134 机构调研与管理层问答', () => {
  const action = 'query_company_ir_activity'
  const route = 'company_ir'
  const symbol = '300308.SZ'
  const october = '1225645972'
  const november = '1225656565'
  const may = '1225311210'
  const versionSha = '89228f0ae38eeea04ae8a41d0f9f3ac80a88a55dc38eb4d1ac92359f315c1bab'
  const sourceCase = process.env.SPEC134_SOURCE_CASE
  const baseURL = process.env.SPEC134_BASE_URL

  type Passage = { text: string; pages: number[] }
  type Evidence = {
    announcement_id: string; source: string; url: string; published_at: string; sha256: string; disclosure_date: string
    verification: string; actual_url?: string
  }
  type Activity = {
    activity_id: string; date?: string; start_time?: string; end_time?: string
    hosts: Array<{ name: string }>; participants: Array<{ name: string }>
    participant_scope?: string; qas: Array<{ number?: string; question?: Passage; answer: Passage }>
    opening: Passage[]; evidence: Evidence
  }
  type IrResult = {
    status: string; rows: Activity[]; notices: Array<Evidence & { schedule?: { date: string } }>
    records: Evidence[]; attempts: Array<Record<string, unknown>>
    coverage: Array<Record<string, unknown>>
    comparison?: { status: string; summary?: string }
  }

  async function newChat(page: Page): Promise<void> {
    await page.goto((baseURL ?? '') + '/market')
    await openChat(page)
    await page.getByRole('button', { name: '新对话', exact: true }).click()
  }

  async function ask(page: Page, id: string, question: string, partialArgs: Record<string, unknown> = {}) {
    const turn = await sendText(page, question)
    const body = page.getByRole('complementary', { name: 'AI 助手' }).locator('article.ai-msg.bot .message-content').last()
    await expect(body).toBeVisible()
    const answer = await body.innerText()
    const sources = await body.locator('a').evaluateAll(links => links.map(link => link.getAttribute('href')))
    const trace = new URL(page.url()).origin + '/api/local/observability/executions/' + turn.meta.trace_id
    const reply = await page.request.get(trace + '/spans?limit=100')
    expect(reply.ok()).toBe(true)
    const spans = (await reply.json()).data.items as Array<{
      kind: string; name: string; status: string; input_payload_id: string; output_payload_id: string
    }>
    await test.info().attach(id + ' 页面答复及工具节点', { contentType: 'application/json',
      body: JSON.stringify({ question, answer, sources, traceId: turn.meta.trace_id,
        sessionId: turn.meta.session_id, tools: turn.tools, outcomes: turn.done.outcomes,
        spans: spans.map(({ kind, name, status }) => ({ kind, name, status })) }, null, 2) })
    expect(turn.tools.map(tool => tool.name)).toEqual([action])
    expect(turn.done.outcomes).toMatchObject([{ kind: route }])
    expect(turn.done.clarifications).toHaveLength(0)
    const node = spans.filter(span => span.kind === 'tool' && span.name === action)
    expect(node).toHaveLength(1)
    expect(node[0].status).toBe('succeeded')
    const [args, result] = await Promise.all([
      readToolPayload(page, trace, node[0].input_payload_id, 'actual_tool_arguments'),
      readToolPayload(page, trace, node[0].output_payload_id, 'raw_tool_result'),
    ])
    const raw = result as unknown as IrResult
    await test.info().attach(id + ' 实际参数及来源回执', { contentType: 'application/json',
      body: JSON.stringify({ traceId: turn.meta.trace_id, args, raw }, null, 2) })
    expect(args).toMatchObject({ symbol, ...partialArgs })
    return { args, raw, answer, sources }
  }

  function exactActivities(run: Awaited<ReturnType<typeof ask>>, ...numbers: string[]): void {
    expect(run.raw.rows.map(row => row.activity_id)).toEqual(numbers)
  }

  function noEdition(run: Awaited<ReturnType<typeof ask>>, identifier: string): void {
    expect(JSON.stringify(run.raw.rows)).not.toContain(identifier)
    expect(JSON.stringify(run.raw.records)).not.toContain(identifier)
    expect(JSON.stringify(run.raw.attempts.filter(attempt => attempt.kind === 'pdf'))).not.toContain(identifier)
    expect(JSON.stringify(run.sources)).not.toContain(identifier)
  }

  test('IR01 IR02 活动清单及追问名单', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const list = await ask(page, 'IR01', '按 2026 年 11 月 4 日能看到的资料，中际旭创从 10 月 27 日起开过哪些电话会？',
      { view: 'list', known_at: '2026-11-04' })
    exactActivities(list, '2026-010', '2026-009')
    expect(list.raw.rows.map(row => [row.start_time, row.end_time, row.evidence.published_at])).toEqual([
      ['21:00:00', '22:00:00', '2026-11-03T23:32:13+08:00'],
      ['20:00:00', '21:00:00', '2026-10-29T23:00:33+08:00'],
    ])
    expect(list.answer).toContain('电话')
    const detail = await ask(page, 'IR02', '10 月 29 日那场谁来的？摩根也来了吗？公司谁接待？',
      { known_at: '2026-11-04' })
    exactActivities(detail, '2026-009')
    const names = ['摩根基金', '摩根大通公司', '摩根资产管理']
    expect(detail.raw.rows[0].participants.map(item => item.name)).toEqual(expect.arrayContaining(names))
    for (const name of [...names, '王晓丽', '王军']) expect(detail.answer).toContain(name)
    expect(detail.sources.some(url => url?.includes(october + '.PDF#page='))).toBe(true)
  })

  test('IR03 IR04 预告先公开，后来追问泰国工厂原话和提问数字', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const pending = await ask(page, 'IR03 16:30',
      '回到 2026 年 5 月 15 日下午四点半，中际旭创网上接待日都说了什么？')
    expect(pending.raw.status).toBe('partial')
    expect(pending.raw.notices.some(item => item.disclosure_date === '2026-05-14')).toBe(true)
    expect(pending.answer).toContain('预告')
    noEdition(pending, may)
    const named = await ask(page, 'IR03 19:30', '晚七点半呢？哪些机构来了？')
    exactActivities(named, '2026-005')
    expect(named.raw.rows[0].participant_scope).toBe('anonymous')
    expect(named.answer).toMatch(/投资者|网上/)
    const quote = await ask(page, 'IR04', '那场泰国工厂怎么说？年化 2800 多万只，公司有确认吗？给我看原话。')
    exactActivities(quote, '2026-005')
    expect(quote.raw.rows[0].qas.some(item => item.answer.pages.includes(2)
      && item.answer.pages.includes(3) && /泰国/.test(item.answer.text))).toBe(true)
    expect(quote.raw.rows[0].qas.some(item => /2800\s*多万/.test(item.question?.text ?? '')
      && !/2800\s*多万/.test(item.answer.text))).toBe(true)
    expect(quote.answer).toContain('泰国')
    expect(quote.answer).toMatch(/提问|问题/)
    expect(quote.answer).toMatch(/未确认|没有确认|未提到|未给|没有给出|未见/)
  })

  test('IR05 两场的 1.6T 出货实际进展', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const run = await ask(page, 'IR05',
      '按 2026 年 10 月 29 日全天能看到的资料，中际旭创 5 月接待日和 10 月 29 日那次放一起看，1.6T 出货有什么进展？',
      { view: 'compare', known_at: '2026-10-29' })
    exactActivities(run, '2026-005', '2026-009')
    expect(run.raw.comparison?.status).toBe('actual_progress')
    expect(run.answer).toMatch(/批量出货|批量交付/)
    expect(run.answer).toMatch(/三季度|第三季度/)
    expect(run.sources.some(url => url?.includes(may + '.PDF#page=2'))).toBe(true)
    expect(run.sources.some(url => url?.includes(october + '.PDF#page=3'))).toBe(true)
  })

  test('IR06 总体需求延续与客户结构调整', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const run = await ask(page, 'IR06',
      '截至 2026 年 11 月 3 日全天，中际旭创 7 月 12 日说 1.6T 需求没变，11 月 3 日又传砍单。公司前后改口了吗？',
      { view: 'compare', known_at: '2026-11-03' })
    exactActivities(run, '2026-006', '2026-010')
    expect(run.raw.comparison?.status).toBe('same_forecast_scope')
    expect(run.answer).toMatch(/维持|延续|没变|没有变|未变|原预期|原预测/)
    expect(run.answer).toMatch(/结构.*调整|调整了.*结构/)
    expect(run.answer).toContain('2027')
    expect(run.sources.some(url => url?.includes('1225420582.PDF#page=3'))).toBe(true)
    expect(run.sources.some(url => url?.includes(november + '.PDF#page=2'))).toBe(true)
  })

  test('IR07 研发方案和技术应用的不同口径', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const run = await ask(page, 'IR07',
      '截至 2026 年 8 月 23 日全天，中际旭创 7 月 12 日和 8 月 23 日两次都聊了 3.2T，量产时间提前了吗？',
      { view: 'compare', known_at: '2026-08-23' })
    exactActivities(run, '2026-006', '2026-008')
    expect(run.raw.comparison?.status).toBe('different_scope')
    expect(run.answer).toContain('量产')
    expect(run.answer).toMatch(/无法|不足|不能/)
    expect(run.answer).toContain('2028')
    expect(run.sources.some(url => url?.includes('1225420582.PDF#page=6'))).toBe(true)
    expect(run.sources.some(url => url?.includes('1225493952.PDF#page=8'))).toBe(true)
  })

  test('IR08 公开前一秒及正式公开当刻', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const checks = [
      ['21:05:00', '回到 2026 年 10 月 29 日晚上九点过五分，当时能看到中际旭创电话会的问答吗？'],
      ['23:00:32', '那到 23:00:32 呢？'],
      ['23:00:33', '那到 23:00:33 呢？'],
    ]
    for (const [at, question] of checks) {
      const run = await ask(page, 'IR08 ' + at, question, { known_at: '2026-10-29T' + at + '+08:00' })
      if (at === '23:00:33') {
        exactActivities(run, '2026-009')
        expect(run.raw.rows[0].evidence.published_at).toBe('2026-10-29T23:00:33+08:00')
        expect(run.raw.rows[0].end_time).toBe('21:00:00')
        expect(run.raw.rows[0].qas.length).toBeGreaterThan(0)
        expect(run.sources.some(url => url?.includes(october))).toBe(true)
      } else {
        expect(run.raw.status).toBe('unavailable')
        expect(run.answer).not.toMatch(/(?:已.{0,4}结束|20:00\s*[-–—至]\s*21:00)/)
        noEdition(run, october)
      }
    }
  })

  test('IR09 最新可见记录重选后再回到用户指定的场次', async ({ page }) => {
    test.skip(Boolean(sourceCase), '隔离源故障使用单独用例')
    await newChat(page)
    const first = await ask(page, 'IR09 22:30',
      '截至 2026 年 11 月 3 日晚上十点半，中际旭创最近一次怎么说 1.6T？',
      { known_at: '2026-11-03T22:30:00+08:00' })
    exactActivities(first, '2026-009')
    noEdition(first, november)

    const end = await ask(page, 'IR09 全天', '那按 11 月 3 日全天，最近一次有说到具体客户的订单吗？',
      { known_at: '2026-11-03' })
    exactActivities(end, '2026-010')
    expect(end.answer).toMatch(/无法逐一|未逐一|商业秘密|未披露/)
    expect(end.sources.some(url => url?.includes(november + '.PDF#page=5'))).toBe(true)

    const earlier = await ask(page, 'IR09 切回十月', '换回 10 月 29 日那场，有说 1.6T 收入占比吗？',
      { known_at: '2026-11-03' })
    exactActivities(earlier, '2026-009')
    expect(earlier.answer).toMatch(/未量化|未披露|未给|没有给|不(?:便|方便)量化/)
    expect(earlier.sources.some(url => url?.includes(october + '.PDF#page=4'))).toBe(true)
  })

  test('正式原文故障后仍使用已核同版原文', async ({ page }) => {
    test.skip(!sourceCase, '需要隔离的正式目录或 PDF 故障注入')
    await newChat(page)
    const run = await ask(page, '同版取证 ' + sourceCase,
      '按 2026 年 10 月 29 日的全天资料，中际旭创这晚电话会有说 1.6T 收入占比吗？')
    exactActivities(run, '2026-009')
    expect(run.raw.rows[0].evidence.sha256).toBe(versionSha)
    expect(run.raw.rows[0].evidence.published_at).toBe('2026-10-29T23:00:33+08:00')
    if (sourceCase === 'mirror') {
      expect(JSON.stringify(run.raw.attempts)).toMatch(/sina/i)
      expect(run.raw.rows[0].evidence.actual_url).toMatch(/sina\.com\.cn/)
    } else if (sourceCase === 'official') {
      expect(JSON.stringify(run.raw.coverage)).toMatch(/irm|ircs|irmcn|互动易|szse_ir/i)
    }
    expect(run.answer).toMatch(/未量化|未披露|未给|没有给|不(?:便|方便)量化/)
    expect(run.sources.some(url => url?.includes(october + '.PDF#page=4'))).toBe(true)
  })
})
