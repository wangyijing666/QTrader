/**
 * 设计令牌一致性测试（六轮审查 P2）
 *
 * 背景：`--color-hover`（11 处使用）与 `--color-text-tertiary`（1 处）此前未在
 * design-tokens.css 定义 → `var()` 无 fallback 时整条声明被丢弃，hover 高亮全部失效。
 *
 * 断言要点：
 *   1. 两个变量已在 :root 中定义且值非空
 *   2. 全量守卫：src 下所有不带 fallback 的 `var(--color-*)` 都必须在令牌表中有定义
 *      （组件内联设置的自定义属性如 --score 不属于 --color-* 命名空间，不受影响）
 */
import { describe, it, expect } from 'vitest'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { dirname, extname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const srcDir = resolve(here, '..', '..')
const tokensPath = join(srcDir, 'styles', 'design-tokens.css')
const tokensCss = readFileSync(tokensPath, 'utf-8')

/** :root 中声明的全部自定义属性 */
const definedTokens = new Set(
  [...tokensCss.matchAll(/(--[a-z0-9-]+)\s*:/g)].map(m => m[1]),
)

function walk(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (['.vue', '.ts', '.css'].includes(extname(p))) out.push(p)
  }
  return out
}

/** 收集 src 下所有「不带 fallback」的 var(--color-*) 使用 */
function collectColorVarsWithoutFallback(): Map<string, string[]> {
  const used = new Map<string, string[]>()
  for (const file of walk(srcDir)) {
    const content = readFileSync(file, 'utf-8')
    for (const m of content.matchAll(/var\((--color-[a-z0-9-]+)\)/g)) {
      const list = used.get(m[1]) ?? []
      list.push(file.slice(srcDir.length + 1))
      used.set(m[1], list)
    }
  }
  return used
}

describe('design-tokens 自定义属性', () => {
  it('P2 修复的两个变量已定义', () => {
    expect(tokensCss).toMatch(/--color-hover:\s*\S+/)
    expect(tokensCss).toMatch(/--color-text-tertiary:\s*\S+/)
  })

  it('所有 var(--color-*) 使用（无 fallback）均有令牌定义', () => {
    const used = collectColorVarsWithoutFallback()
    // 至少确认 P2 涉及的两个变量确实被使用（防止断言空转）
    expect(used.has('--color-hover')).toBe(true)
    expect(used.has('--color-text-tertiary')).toBe(true)

    const missing = [...used.entries()]
      .filter(([name]) => !definedTokens.has(name))
      .map(([name, files]) => `${name} (${[...new Set(files)].join(', ')})`)

    expect(missing).toEqual([])
  })
})
