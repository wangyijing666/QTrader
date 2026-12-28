/**
 * E2E 冒烟测试 — Playwright
 * 覆盖 5 条核心用户路径，验证前端不白屏、关键元素存在、无 JS 报错。
 *
 * 前置条件：Flask 后端运行在 :5858
 */
import { test, expect } from '@playwright/test'

test.beforeEach(async ({ page }) => {
  // 冒烟只验收可读流程，禁止测试页面提交真实写入或触发付费取数。
  await page.route('**/api/**', async route => {
    const request = route.request()
    if (request.method() !== 'GET') return route.abort()
    const url = new URL(request.url())
    if (url.pathname.endsWith('/intraday/batch') && url.searchParams.has('backfill')) {
      url.searchParams.set('backfill', '0')
      return route.continue({ url: url.toString() })
    }
    return route.continue()
  })
})

test.afterEach(async ({ page }) => {
  // 刷新页面可能留下正在读取月历的拦截器，先等响应完成再由测试框架关闭页面。
  await page.unrouteAll({ behavior: 'wait' })
})

test.describe('核心页面冒烟测试', () => {
  test('行情页加载不白屏，5 个 Section 子组件存在', async ({ page }) => {
    await page.goto('/market')
    await expect(page.getByRole('heading', { name: '行情', exact: true })).toBeVisible()
    await expect(page.locator('.market-page .market-section-host')).toHaveCount(5)
    await expect(page.locator('.overview-card')).toBeVisible()
    await expect(page.getByRole('navigation', { name: '主导航' })).toBeVisible()
  })

  test('持仓页加载，表格区域渲染', async ({ page }) => {
    await page.goto('/holdings')
    await expect(page.getByRole('heading', { name: '持仓', exact: true })).toBeVisible()
    await expect(page.locator('.holdings-page')).toBeVisible()
    await expect(page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: '持仓' }))
      .toHaveAttribute('aria-current', 'page')
  })

  test('策略页加载，策略列表渲染', async ({ page }) => {
    await page.goto('/strategy')
    await expect(page.locator('.strategy-tree .tree-item').first()).toBeVisible()
    const content = await page.textContent('body')
    expect(content?.length).toBeGreaterThan(20)
    // 不应有 "Cannot read" 或 "undefined" 等 JS 错误文字
    expect(content).not.toContain('Cannot read properties')
    expect(content).not.toContain('is not a function')
  })

  test('AI 对话面板可打开，输入框可用', async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', (err) => errors.push(err.message))
    await page.goto('/')
    const aiToggle = page.getByRole('button', { name: 'AI 助手', exact: true })
    await expect(aiToggle).toBeVisible()
    if (await aiToggle.getAttribute('aria-expanded') !== 'true') await aiToggle.click()
    await expect(page.getByLabel('输入消息', { exact: true })).toBeEditable()
    await page.getByRole('button', { name: '关闭 AI 面板' }).click()
    await expect(aiToggle).toHaveAttribute('aria-expanded', 'false')
    // 至少不应该有严重错误
    const criticalErrors = errors.filter(e => !e.includes('ResizeObserver'))
    expect(criticalErrors).toHaveLength(0)
  })

  test('旧定时任务地址进入总览，旧其他任务地址打开日 K', async ({ page }) => {
    await page.goto('/cron')
    await expect(page).toHaveURL(/\/data-center\?dataset=overview/)
    await expect(page.getByRole('heading', { name: '数据总览' })).toBeVisible()
    const navigation = page.getByRole('navigation', { name: '数据分类' })
    await expect(navigation.getByRole('link')).toHaveCount(12)
    await expect(navigation.getByRole('link', { name: '分时质量' })).toBeVisible()
    await expect(navigation.getByRole('link', { name: '盘前晨报' })).toBeVisible()
    await expect(navigation.getByRole('link', { name: '盘后复盘' })).toBeVisible()
    await expect(navigation.getByRole('link', { name: '板块轮动' })).toBeVisible()
    await expect(navigation.getByRole('link', { name: '其他任务' })).toHaveCount(0)

    await page.goto('/data-center?dataset=tasks&task=plan_review')
    await expect(page.getByRole('heading', { name: '日 K 完整度' })).toBeVisible()
    await expect(navigation.getByRole('link', { name: '日 K', exact: true })).toHaveAttribute('aria-current', 'page')
    const sidebar = page.getByRole('navigation', { name: '主导航' })
    await sidebar.getByRole('button', { name: '盘前晨报' }).click()
    await expect(page).toHaveURL(/\/brief$/)
    await sidebar.getByRole('button', { name: '盘后复盘' }).click()
    await expect(page).toHaveURL(/\/review$/)
  })

  test('板块轮动从左侧独立打开，历史深链刷新后保持日期和窗口', async ({ page }) => {
    await page.goto('/data-center')
    const entry = page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: '板块轮动' })
    await entry.click()
    await expect(page).toHaveURL(/\/sector-rotation$/)
    await expect(entry).toHaveAttribute('aria-current', 'page')
    await expect(page.getByRole('heading', { name: '板块轮动', level: 1 })).toBeVisible()

    await page.goto('/sector-rotation?mode=daily&group=industry&date=2000-01-03&window=20')
    await page.reload()
    await expect(page.getByLabel('交易日', { exact: true })).toHaveValue('2000-01-03')
    await expect(page.getByLabel('交易日窗口', { exact: true })).toHaveValue('20')
    await expect(page.getByRole('status').filter({ hasText: '尚无已发布的板块日终轮动结果' })).toBeVisible()
  })
})

test('日线写入显示真实计数，切换日期和刷新后保留', async ({ page }, testInfo) => {
  let phase = 'saving_mysql'
  let writeProgress: { processed: number; total: number } | null = { processed: 0, total: 14579 }
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  // 浏览器验收只拦截本测试的读取响应，不触发生产导入或停止。
  await page.route('**/api/local/tasks/*/trigger', route => route.abort())
  await page.route('**/api/local/tasks/*/stop', route => route.abort())
  await page.route('**/api/local/data-center/kline/calendar*', async route => {
    const url = new URL(route.request().url())
    url.searchParams.set('month', '2026-11')
    const response = await route.fetch({ url: url.href })
    await route.fulfill({ response })
  })
  await page.route('**/api/local/tasks', async route => {
    const response = await route.fetch()
    const body = await response.json()
    body.data.tasks = body.data.tasks.map((task: { key: string }) => task.key === 'tdx_import'
      ? { ...task, running: true, target_date: '2026-11-17', gap_month: null, cancel_requested: false,
          cancelled: false, phase, file_progress: null, write_progress: writeProgress }
      : task)
    await route.fulfill({ response, json: body })
  })

  await page.goto('/data-center')
  const operation = page.locator('.kline-operation-progress')
  await expect(operation).toContainText('本阶段已写入 0 / 14,579 条 · 0%')
  await expect(operation.locator('progress')).toHaveAttribute('value', '0')
  writeProgress = { processed: 5000, total: 14579 }
  await expect(operation).toContainText('本阶段已写入 5,000 / 14,579 条 · 34.3%')
  await page.locator('button[data-date="2026-11-17"]').click()
  await expect(operation.locator('progress')).toHaveAttribute('aria-label', '所选日 K 导入进度')
  await operation.scrollIntoViewIfNeeded()
  await page.screenshot({ path: testInfo.outputPath('kline-write-wide.png'), fullPage: true })

  const closeAiPanel = page.getByRole('button', { name: '关闭 AI 面板' })
  if (await closeAiPanel.isVisible()) await closeAiPanel.click()
  await operation.scrollIntoViewIfNeeded()
  await expect(operation).toContainText('本阶段已写入 5,000 / 14,579 条 · 34.3%')
  await operation.getByText('本阶段已写入 5,000 / 14,579 条 · 34.3%', { exact: true }).click({ trial: true })
  expect(await operation.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('kline-write-verified.png'), fullPage: true })
  await page.reload()
  await expect(operation.locator('progress')).toHaveAttribute('value', '5000')
  await expect(operation).toContainText('2026-11-17 正在写入日线及校验记录…')

  phase = 'verifying_mysql'
  writeProgress = null
  await expect(operation).toContainText('正在核对 MySQL 日线覆盖…')
  await expect(operation.locator('progress')).not.toHaveAttribute('value')
  await expect(operation).not.toContainText('本阶段已写入')
  expect(errors).toEqual([])
})

test.describe('无 JS 运行时错误', () => {
  test('所有核心页面无 unhandled error', async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', (err) => errors.push(err.message))

    const routes = ['/', '/holdings', '/strategy', '/data-center', '/settings']
    for (const route of routes) {
      await page.goto(route)
      await page.waitForTimeout(1500)
    }

    // 过滤掉已知的无害错误（如 ResizeObserver）
    const criticalErrors = errors.filter(e =>
      !e.includes('ResizeObserver') &&
      !e.includes('AbortError') &&
      !e.includes('NetworkError')
    )
    expect(criticalErrors).toHaveLength(0)
  })
})
