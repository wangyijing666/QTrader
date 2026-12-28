/** 在 5858 提供的页面上核对全屏桌面截图和导航状态。 */
import { expect, test, type Page } from '@playwright/test'

// 固定只读输入，使像素差异来自界面，并避免将本机账户、告警写入截图。
const account = { total_asset: 10000, cash: 9000, market_value: 1000, position_profit: 50 }
const holding = {
  stock_code: '600000.SH', stock_name: '示例持仓', volume: 100, can_use_volume: 100,
  avg_price: 9.5, last_price: 10, market_value: 1000, profit: 50, profit_ratio: 5.26,
  today_net_profit: 10, today_net_profit_ratio: 1.01, cumulative_net_profit: 50,
  cumulative_net_profit_ratio: 5.26, position_ratio: 10, is_closed: false, today_deals: [],
}
const tradeDate = '2026-12-02'
const readAt = '2026-12-02T15:10:00+08:00'
const accountRevision = 'visual-fixture'
const activity = { code: 200, account_revision: accountRevision, data: [], source: 'qmt_shared', trade_date: tradeDate, read_at: readAt }
const responses: Record<string, unknown> = {
  '/api/health': { status: 'ok', data_source: { degraded: false, disabled: false } },
  '/api/local/tasks/gaps': { code: 200, data: { has_gap: false, gaps: [] } },
  '/api/local/plans/alerts': { code: 200, account_revision: accountRevision,
    data: { alerts: [], alert_date: new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10), has_more: false } },
  '/api/local/notifications/unread-count': { code: 200, data: { count: 0 } },
  '/api/local/watchlist': { code: 200, data: { codes: [] } },
  '/api/local/account/risk/close-factors': { code: 200, data: {
    status: 'pending', trade_date: tradeDate, reason: '当日收盘因子尚未归档',
  } },
  '/api/local/account/health': { code: 200, data: { connected: true } },
  '/api/local/account/asset': { code: 200, account_revision: accountRevision, data: account },
  '/api/local/account/portfolio/summary': { code: 200, account_revision: accountRevision, data: {
    ...account, holding_count: 1, position_ratio: 10, positions_ok: true, positions_verified: true,
    today_net_profit: 10, today_net_profit_ratio: 0.10, positions: [holding],
    holding_rows: [holding], trade_date: tradeDate, read_at: readAt,
  } },
  '/api/local/account/orders': activity,
  '/api/local/account/deals': activity,
  '/api/local/strategy/list': { code: 200, data: [
    { key: 'ma-crossover', name: '双均线金叉死叉', timeframe: '1d', kind: 'indicator' },
    { key: 'intraday-t', name: '分时做T系统：量价+MACD红绿柱', timeframe: '1m', kind: 'indicator' },
  ] },
  '/api/local/strategy/counts': { code: 200, data: { total: 2, builtin: 2, user: 0 } },
}

function mainNavigation(page: Page) {
  return page.getByRole('navigation', { name: '主导航' })
}

function sidebar(page: Page) {
  return page.locator('.sidebar').filter({ has: mainNavigation(page) })
}

async function expectPageScreenshot(page: Page, filename: string) {
  const toggle = page.getByRole('button', { name: 'AI 助手', exact: true })
  if (await toggle.getAttribute('aria-expanded') === 'true') await toggle.click()
  // 页内就绪断言完成后，等待本页操作退出底栏，时间戳随之消失。
  await expect(page.locator('.status-label.idle')).toBeVisible({ timeout: 10000 })
  await expect(page).toHaveScreenshot(filename, { fullPage: true, maxDiffPixelRatio: 0.01 })
}

test.describe('视觉回归测试', () => {
  test.beforeEach(async ({ page }) => {
    await page.route(url => url.pathname in responses, route =>
      route.fulfill({ json: responses[new URL(route.request().url()).pathname] }))
    await page.route('**/api/agent/**', route => {
      if (route.request().method() !== 'GET') return route.abort()
      return route.fulfill({ json: { code: 200, data: [] } })
    })
    // 这组测试的行情与告警只来自上述固定场景。
    await page.routeWebSocket('**/ws/market', () => {})
  })

  test('持仓页截图对比', async ({ page }) => {
    await page.goto('/')
    await expect(page.getByRole('heading', { name: '持仓', exact: true })).toBeVisible()
    await expect(page.getByRole('table', { name: '持仓明细' }).getByText('示例持仓')).toBeVisible()
    await expect(page.getByText('自选股', { exact: true })).toBeVisible()
    await expectPageScreenshot(page, 'holdings-page.png')
  })

  test('策略页截图对比', async ({ page }) => {
    await page.goto('/strategy')
    await expect(page.getByRole('heading', { name: '策略', exact: true })).toBeVisible()
    await expect(page.getByText('双均线金叉死叉', { exact: true })).toBeVisible()
    await expect(page.getByText('分时做T系统：量价+MACD红绿柱', { exact: true })).toBeVisible()
    await expect(page.getByRole('region', { name: '策略内容' })).toContainText('从左侧选择一个策略')
    await expectPageScreenshot(page, 'strategy-page.png')
  })

  test('持仓页关键样式验证', async ({ page }) => {
    await page.goto('/')
    await expect(sidebar(page)).toHaveCSS('width', '180px')
    await expect(page.getByRole('main')).toContainText('持仓明细')
    await expect(page.locator('body')).toHaveCSS('font-size', '13px')
  })

  test('侧边栏导航项样式', async ({ page }) => {
    await page.goto('/')
    const nav = mainNavigation(page)
    const holdings = nav.getByRole('button', { name: '持仓', exact: true })
    const strategy = nav.getByRole('button', { name: '策略', exact: true })
    await expect(holdings).toHaveAttribute('aria-current', 'page')
    await strategy.click()
    await expect(page).toHaveURL(/\/strategy$/)
    await expect(page.getByRole('heading', { name: '策略', exact: true })).toBeVisible()
    await expect(nav.locator('[aria-current="page"]')).toHaveCount(1)
    await expect(strategy).toHaveAttribute('aria-current', 'page')
    await expect(strategy).toHaveCSS('background-color', 'rgba(26, 115, 232, 0.2)')
    await expect(holdings).not.toHaveAttribute('aria-current', 'page')
  })

  test('响应式 - 桌面端布局', async ({ page }) => {
    await page.goto('/')
    await expect(sidebar(page)).toBeVisible()
    const main = await page.getByRole('main').boundingBox()
    const side = await sidebar(page).boundingBox()
    expect(main!.x).toBeGreaterThanOrEqual(side!.x + side!.width)
  })

  test('持仓页与侧栏配色一致性', async ({ page }) => {
    await page.goto('/')
    await expect(sidebar(page)).toHaveCSS('background-color', 'rgb(0, 21, 41)')
    await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(240, 242, 245)')
    await expect(page.locator('.account-overview')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
    await expect(page.locator('.watchlist-card')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
  })

  test('AI 助手面板可打开', async ({ page }) => {
    await page.goto('/')
    const toggle = page.getByRole('button', { name: 'AI 助手', exact: true })
    if (await toggle.getAttribute('aria-expanded') === 'true') await toggle.click()
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')
    await toggle.click()
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await expect(page.getByRole('complementary', { name: 'AI 助手' }).getByRole('textbox', { name: '输入消息' })).toBeVisible()
  })
})
