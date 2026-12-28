import { expect, test } from '@playwright/test'

const traceId = 'a'.repeat(32)
const continuationId = '8'.repeat(32)
const spanId = 'b'.repeat(32)
const requestId = 'c'.repeat(32)
const responseId = 'd'.repeat(32)
const toolRawId = '6'.repeat(32)
const toolDeliveryId = '7'.repeat(32)
const toolPosition = 'messages[1].content[INFO].action_runtime.round_state.last_round_result[0]'
const stamp = '2026-11-18T02:15:00+00:00'

const execution = {
  trace_id: traceId, entrypoint: 'chat.web', record_version: 2, session_id: 'browser-test',
  status: 'succeeded', outcome: 'completed', evidence_state: 'complete',
  started_at: stamp, heartbeat_at: stamp, finished_at: stamp, missing: [],
  calls: {
    model_requests: 1, model_attempts: 2, model_attempts_unconfirmed: 0,
    tool_executions: 1, tool_executions_unconfirmed: 0, tool_consumptions: 2,
  },
}

test.use({ baseURL: process.env.QTRADER_EVIDENCE_UI_URL ?? 'http://127.0.0.1:5858' })

test('执行详情支持澄清跳转、工具正文对照、分页及 Esc 关闭', async ({ page }, testInfo) => {
    const width = page.viewportSize()!.width
    const payloadReads: string[] = []
    const errors: string[] = []
    page.on('pageerror', (error) => errors.push(error.message))
    await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
      const url = new URL(route.request().url())
      const root = '/api/local/observability/executions'
      const target = `${root}/${traceId}`
      const continued = `${root}/${continuationId}`
      const response = (data: unknown) => route.fulfill({ json: { code: 200, data } })
      if (url.pathname === root) return response({ items: [execution], next_cursor: null })
      if (url.pathname === target) return response(execution)
      if (url.pathname === continued) return response({ ...execution, trace_id: continuationId })
      if (url.pathname === `${continued}/spans`) return response({ items: [], next_cursor: null })
      if (url.pathname === `${target}/clarifications` || url.pathname === `${continued}/clarifications`) {
        const origin = url.pathname.startsWith(target)
        return response({
          items: [{
            seq: 7, direction: origin ? 'continuation' : 'origin', task_id: '1',
            peer_trace_id: origin ? continuationId : traceId,
            clarification_id: 'fixture-clarification', started_at: stamp,
          }],
          next_after_seq: null,
        })
      }
      if (url.pathname === `${target}/spans`) return response({
        items: [{
          span_id: spanId, parent_span_id: null, parent_missing: false, name: '拆分用户请求', kind: 'model_attempt',
          owner: 'httpx', status: 'succeeded', started_at: stamp, finished_at: stamp, duration_ms: 152,
          input_payload_id: requestId, output_payload_id: responseId, attempt_index: 1,
        }],
        next_cursor: null,
      })
      if (url.pathname === `${target}/events`) return response({
        items: [{
          seq: 5, event_id: 'e'.repeat(32), event_type: 'span.started', occurred_at: stamp,
          payload_id: requestId, payload_label: '实际模型请求',
          data: { tool_input: { observed: [{
            action_call_id: 'act_call_browser', tool: 'get_market_quote',
            raw_tool_payload_id: toolRawId, framework_payload_id: toolDeliveryId,
            location: toolPosition, matches_initial_preview: true,
          }] } },
        }],
        next_after_seq: null,
      })
      if (url.pathname.startsWith(`${target}/payloads/`)) {
        const id = url.pathname.split('/').pop()
        const index = Number(url.searchParams.get('chunk'))
        const input = id === requestId
        const output = id === toolRawId ? '{"原始列": ["字段40"]}'
          : id === toolDeliveryId ? '{"initial_preview_projection": {"changes": [{"omitted_keys": ["字段40"]}]}}'
            : '供应商原始返回'
        payloadReads.push(`${id}:${index}`)
        return response({
          payload_id: id, trace_id: traceId, label: input ? '模型请求' : '原始响应', format: 'text',
          sha256: 'f'.repeat(64), redacted: true, capture_complete: true, producer_complete: !input,
          original_bytes: input ? 260000 : 30, stored_bytes: input ? 260000 : 30,
          chunk_index: index, chunk_count: input ? 2 : 1, next_chunk: input && index === 0 ? 1 : null,
          text: input ? (index === 0 ? `第一块\n${'中'.repeat(80000)}` : '第二块\n剩余的模型请求') : output,
        })
      }
      return route.fulfill({ status: 503, json: { code: 503, msg: '浏览器验收仅提供执行证据接口' } })
    })

    await page.goto('/observability')
    await page.getByText('执行证据记录', { exact: true }).click()
    const trigger = page.getByRole('button', { name: /网页对话/ })
    await trigger.click()
    const drawer = page.getByRole('dialog', { name: '执行追踪' })
    await expect(drawer).toBeVisible()
    const clarificationLinks = drawer.getByText('关联澄清', { exact: true })
    await clarificationLinks.focus()
    await page.keyboard.press('Enter')
    await drawer.getByRole('button', { name: '查看子任务 1 的续答轮' }).click()
    await expect(drawer.locator('.trace-sub')).toHaveText(continuationId)
    await clarificationLinks.click()
    await drawer.getByRole('button', { name: '查看子任务 1 的发起轮' }).click()
    await expect(drawer.locator('.trace-sub')).toHaveText(traceId)

    const counts = drawer.getByText('本轮调用计数', { exact: true })
    await counts.focus()
    await page.keyboard.press('Enter')
    await expect(drawer.getByText('已确认的模型请求尝试', { exact: true })).toBeVisible()
    await expect(drawer.getByText('工具结果消费', { exact: true })).toBeVisible()
    await page.keyboard.press('Enter')
    await drawer.getByRole('button', { name: /拆分用户请求/ }).click()
    expect(payloadReads).toEqual([])
    await drawer.getByText('实际模型请求', { exact: true }).click()
    await expect(drawer.getByRole('navigation', { name: '正文章节' })).toContainText('第 1 / 2 块')
    await drawer.getByRole('button', { name: '下一块' }).click()
    await expect(drawer.locator('pre[aria-label="实际模型请求"]')).toContainText('剩余的模型请求')
    await drawer.getByText('原始响应', { exact: true }).click()
    await expect(drawer.locator('pre[aria-label="原始响应"]')).toContainText('供应商原始返回')
    await drawer.getByText('工具结果来源', { exact: true }).focus()
    await page.keyboard.press('Enter')
    await expect(drawer.getByText(toolPosition, { exact: true })).toBeVisible()
    expect(payloadReads).toEqual([`${requestId}:0`, `${requestId}:1`, `${responseId}:0`])
    await drawer.getByText('工具原始返回', { exact: true }).click()
    await expect(drawer.locator('pre[aria-label="工具原始返回"]')).toContainText('字段40')
    await drawer.getByText('框架交付和裁剪记录', { exact: true }).click()
    await expect(drawer.locator('pre[aria-label="框架交付和裁剪记录"]')).toContainText('omitted_keys')
    await expect(drawer.locator('pre[aria-label="工具原始返回"]')).toBeVisible()
    await expect(drawer.locator('pre[aria-label="实际模型请求"]')).toBeVisible()
    const canvas = await drawer.boundingBox()
    expect(canvas?.width).toBeLessThanOrEqual(width)
    expect(await drawer.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1)
    expect(await drawer.locator('.trace-panel').evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1)
    expect(payloadReads).toEqual([`${requestId}:0`, `${requestId}:1`, `${responseId}:0`, `${toolRawId}:0`, `${toolDeliveryId}:0`])
    await page.screenshot({ path: testInfo.outputPath(`execution-evidence-${width}.png`) })
    await page.keyboard.press('Escape')
    await expect(drawer).toBeHidden()
    await expect(trigger).toBeFocused()
    expect(errors).toEqual([])
  })
