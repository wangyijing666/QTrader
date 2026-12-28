/**
 * 交互式按钮 — AI 输出中的 JSON 块解析（独立模块，便于 vitest 直接测试）
 *
 * 解析 AI 输出末尾 ```json { "interactive_actions": [...] } ``` 块：
 * - 匹配成功 → 返回 { cleanContent, actions }，cleanContent 为剔除 JSON 块后的正文
 * - 无块 / JSON 非法 / 空数组 → null
 */
import type { InteractiveAction } from '@/types'

// 匹配代码块包裹的JSON
const JSON_BLOCK_RE = /```json\s*\{\s*"interactive_actions":\s*(\[[\s\S]*?\])\s*\}\s*```/
// 匹配无代码块的裸JSON（以 { 开头，包含 interactive_actions）
const BARE_JSON_RE = /\{\s*"interactive_actions":\s*(\[[\s\S]*?\])\s*\}/

export function parseInteractiveActions(content: string): { cleanContent: string; actions: InteractiveAction[] } | null {
  // 首先尝试匹配代码块包裹的JSON
  let match = content.match(JSON_BLOCK_RE)
  let jsonStr = ''
  let isCodeBlock = true

  // 如果没有匹配到代码块JSON，尝试匹配裸JSON
  if (!match) {
    match = content.match(BARE_JSON_RE)
    isCodeBlock = false
  }

  if (!match) return null

  jsonStr = match[1]

  try {
    const actions = JSON.parse(jsonStr) as InteractiveAction[]
    if (!Array.isArray(actions) || actions.length === 0) return null
    // 移除匹配的JSON（包括可能的代码块标记）
    const cleanContent = isCodeBlock
      ? content.replace(JSON_BLOCK_RE, '').trim()
      : content.replace(BARE_JSON_RE, '').trim()
    return { cleanContent, actions }
  } catch {
    return null
  }
}