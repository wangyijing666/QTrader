/**
 * 构建与开发服务器性能配置守卫。
 *
 * 背景：Vitest 覆盖率报告写入 client/ui/coverage 后，Vite 会监听这些 HTML
 * 并连续触发页面重载，实测可将开发服务器 CPU 持续推到 140% 以上。
 */
import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const configPath = resolve(here, '..', '..', '..', 'vite.config.ts')

describe('Vite 开发服务器监听范围', () => {
  it('忽略覆盖率报告目录，避免报告写入触发全站重载', () => {
    const source = readFileSync(configPath, 'utf-8')
    expect(source).toMatch(/watch\s*:\s*\{[^}]*ignored\s*:\s*\[[^\]]*\*\*\/coverage\/\*\*/s)
  })
})
