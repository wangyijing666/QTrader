import { defineConfig, devices } from '@playwright/test'
import { qhd, currentDisplay } from './e2e/displaySizes'

const agentLive = process.env.QTRADER_AGENT_LIVE === '1'

/**
 * Playwright E2E 配置
 * 指向 Flask 后端 :5858（Vue 前端由 Flask 静态文件服务）
 */
export default defineConfig({
  testDir: './e2e',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: agentLive ? 0 : process.env.CI ? 2 : 1,
  workers: process.env.CI ? 1 : undefined,
  reporter: process.env.CI ? 'html' : 'list',
  use: {
    baseURL: agentLive ? 'http://127.0.0.1:5173' : 'http://127.0.0.1:5858',
    trace: agentLive ? 'off' : 'on-first-retry',
    screenshot: agentLive ? 'off' : 'only-on-failure',
  },
  projects: [
    {
      name: 'chromium',
      testIgnore: '**/agent-live.spec.ts',
      use: { ...devices['Desktop Chrome'], viewport: qhd },
    },
    {
      name: 'chromium-current',
      testIgnore: '**/agent-live.spec.ts',
      use: { ...devices['Desktop Chrome'], viewport: currentDisplay },
    },
    ...(agentLive ? [{
      name: 'agent-live',
      testMatch: '**/agent-live.spec.ts',
      use: { ...devices['Desktop Chrome'], headless: false, viewport: currentDisplay },
    }] : []),
  ],
  // 如果需要自动启动 Flask 后端，取消下面的注释：
  // webServer: {
  //   command: '.venv/Scripts/python.exe -m client.app.server',
  //   url: 'http://127.0.0.1:5858',
  //   reuseExistingServer: !process.env.CI,
  //   timeout: 30000,
  // },
})
