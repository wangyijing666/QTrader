/**
 * 交互式按钮解析测试（迁移自 tests/test_interactive_actions.py —— 原文件误放为 .py，
 * pytest 收集报 SyntaxError 且 vitest 永不收集；现移到正确位置并测试真实实现）
 */
import { describe, it, expect } from 'vitest'

import { parseInteractiveActions } from './interactiveActions'

describe('交互式按钮解析', () => {
  it('应正确解析包含交互式按钮的 AI 输出', () => {
    const aiOutput = `**建议动作：持有**（置信度 75%）

**理由**：当前处于震荡市，但个股基本面稳健，建议持有观望。

**风险**：市场整体偏弱，注意仓位控制。

**计划**：
- 目标仓位：15%
- 止盈：价格涨至 1800 元 → 减仓 50%
- 止损：价格跌破 1650 元 → 清仓
- 加仓：回调至 1700 元且成交量放大 → 加仓 20%

\`\`\`json
{
  "interactive_actions": [
    {"type": "button", "label": "✓ 确认写入", "command": "确认写入 600519.SH", "style": "primary"},
    {"type": "button", "label": "✗ 取消", "command": "取消生成", "style": "secondary"}
  ]
}
\`\`\``

    const result = parseInteractiveActions(aiOutput)

    expect(result).not.toBeNull()
    expect(result!.actions).toHaveLength(2)
    expect(result!.actions[0]).toEqual({
      type: 'button',
      label: '✓ 确认写入',
      command: '确认写入 600519.SH',
      style: 'primary',
    })
    expect(result!.actions[1]).toEqual({
      type: 'button',
      label: '✗ 取消',
      command: '取消生成',
      style: 'secondary',
    })
    expect(result!.cleanContent).toContain('**建议动作：持有**')
    expect(result!.cleanContent).not.toContain('```json')
  })

  it('应返回 null 当没有交互式按钮时', () => {
    const aiOutput = `**建议动作：持有**（置信度 75%）

**理由**：当前处于震荡市，但个股基本面稳健，建议持有观望。`

    const result = parseInteractiveActions(aiOutput)
    expect(result).toBeNull()
  })

  it('应解析 JSON 块并返回 1 个按钮', () => {
    const aiOutput = `**建议动作：持有**

\`\`\`json
{
  "interactive_actions": [
    {"type": "button", "label": "确认", "command": "确认写入 600519.SH", "style": "primary"}
  ]
}
\`\`\``

    const result = parseInteractiveActions(aiOutput)
    expect(result).not.toBeNull()
    expect(result!.actions).toHaveLength(1)
  })

  it('应正确处理多个按钮', () => {
    const aiOutput = `测试内容

\`\`\`json
{
  "interactive_actions": [
    {"type": "button", "label": "✓ 确认写入", "command": "确认写入 600519.SH", "style": "primary"},
    {"type": "button", "label": "修改后写入", "command": "修改并写入 600519.SH", "style": "secondary"},
    {"type": "button", "label": "✗ 取消", "command": "取消生成", "style": "secondary"}
  ]
}
\`\`\``

    const result = parseInteractiveActions(aiOutput)
    expect(result).not.toBeNull()
    expect(result!.actions).toHaveLength(3)
    expect(result!.actions[0].label).toBe('✓ 确认写入')
    expect(result!.actions[1].label).toBe('修改后写入')
    expect(result!.actions[2].label).toBe('✗ 取消')
  })

  it('应返回 null 当 JSON 格式非法时', () => {
    const aiOutput = `测试内容

\`\`\`json
{
  "interactive_actions": [
    {"type": "button", "label": "确认", "command": 这是非法JSON
  ]
}
\`\`\``

    const result = parseInteractiveActions(aiOutput)
    expect(result).toBeNull()
  })

  it('应返回 null 当 actions 为空数组时', () => {
    const aiOutput = `测试内容

\`\`\`json
{
  "interactive_actions": []
}
\`\`\``

    const result = parseInteractiveActions(aiOutput)
    expect(result).toBeNull()
  })
})