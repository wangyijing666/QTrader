const labels: Record<string, string> = {
  running: '运行中',
  succeeded: '执行成功',
  failed: '失败',
  cancelled: '已停止',
  interrupted: '已中断',
  completed: '已完成',
  partial: '部分完成',
  no_data: '无数据',
  needs_clarification: '等待澄清',
  needs_confirmation: '等待确认',
  waiting_clarification: '等待澄清',
  waiting_confirmation: '等待确认',
  condition_false: '条件不成立',
  condition_unmet: '条件不成立',
  condition_unknown: '条件待核对',
  unsupported: '当前不支持',
  recording: '采集中',
  complete: '完整',
  expired: '已过期',
  legacy_unavailable: '历史正文未采集',
  not_received: '未收到响应',
  unknown: '待核对',
}

const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
})

/** 统一呈现服务器提供的状态，保留将来版本的未知值。 */
export function executionState(value: string | null | undefined): string {
  return value ? (labels[value] ?? value) : '待确认'
}

export function evidenceTime(value: string | null | undefined): string {
  if (!value) return '待确认'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '时间不可用' : clock.format(date)
}

const vocabulary: Record<string, string> = {
  automatic_injection: '检索本轮可用记忆',
  query_embedding: '生成检索向量',
  siliconflow: 'SiliconFlow 服务请求',
  chat_task_model: '准备并校验模型请求',
  openai_compatible: '调用模型网关',
  analysis: '分析交付',
  task_split: '识别意图与交付范围',
  evidence_scope: '按范围并行取证',
  analysis_reasoning: '综合研判',
  analysis_answer: '撰写或修订正文',
  show_chart: '生成回答图表',
  analysis_audit: '独立复核',
  'routing.joint_research': '合并相关分析的交付',
  'analysis.evidence_joined': '归并各范围的原始依据',
  'analysis.publication_gap': '检查到正文缺项',
  'analysis.publication_repair': '用已有依据修订正文',
  'analysis.publication_incomplete': '记录未通过的修订',
  'analysis.bar_calculated': '按核准日线字段计算',
  'analysis.minute_price_basis': '校正分钟末价与日线极值的表述',
  'analysis.chart_request_rejected': '图表请求未通过校验',
  'span.started': '节点开始',
  'span.finished': '节点结束',
  'trace.started': '执行开始',
  'trace.finished': '执行结束',
  'payload.referenced': '引用来源正文',
  'evidence.missing': '证据缺失',
  'chat.input': '收到用户请求',
  'model.parsed': '解析供应商响应',
  'model.parse.failed': '响应解析失败',
  'model.validated': '校验模型消息',
  'model.validation.failed': '模型消息校验失败',
  'tool.framework.delivery': '框架交付工具结果',
  'tool.framework_consumed': '角色读取工具结果',
  'tool.retrying': '工具重新派发',
  'chat.reply_sources': '最终答复的引用编号',
  'tool.retry_skipped': '本轮预算已用尽，工具结束',
  'analysis.format_repair': '修复分析模型输出',
  'analysis.audit_format_repair': '修复复核模型输出',
  'context.conclusion.tools': '收尾材料裁剪',
  'sse.delivery.intent': '提交发送意图',
  'sse.delivery.handed_off': '交给发送层',
  'sse.delivery.closed': '连接关闭',
  'task.phase.entered': '进入任务阶段',
  'task.files.progress': '文件处理进度',
  'task.mysql.progress': '数据库写入进度',
  'task.stop.observed': '收到停止请求',
  'task.history.terminal': '确认任务历史状态',
  'plan.confirm.precondition': '读取原确认卡',
  'plan.confirm.normalized': '规范化确认内容',
}

export function evidenceEventLabel(value: string): string {
  return vocabulary[value] ?? value
}

type ToolInputSource = {
  actionId: string
  name: string
  reused: boolean
  rawPayloadId: string | null
  deliveryPayloadId: string | null
  positions: Array<{ location: string; note: string | null }>
  omission: string | null
}

function evidenceRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

export function evidencePayloadId(value: unknown): string | null {
  return typeof value === 'string' && /^[a-f0-9]{32}$/.test(value) ? value : null
}

/** 同一次调用的多处投递共用正文入口，仍保留请求中的各个位置。 */
export function modelToolSources(data: Record<string, unknown> | null): ToolInputSource[] {
  const input = evidenceRecord(data?.tool_input)
  const observed = Array.isArray(input?.observed) ? input.observed : []
  const unmatched = Array.isArray(input?.unmatched) ? input.unmatched : []
  const sources = new Map<string, ToolInputSource>()
  for (const value of [...observed, ...unmatched]) {
    const row = evidenceRecord(value)
    if (!row || typeof row.action_call_id !== 'string' || !row.action_call_id) continue
    const source: ToolInputSource = sources.get(row.action_call_id) ?? {
      actionId: row.action_call_id,
      name: typeof row.tool === 'string' && row.tool ? row.tool : '工具调用',
      reused: row.reused === true,
      rawPayloadId: evidencePayloadId(row.raw_tool_payload_id),
      deliveryPayloadId: evidencePayloadId(row.framework_payload_id),
      positions: [],
      omission: null,
    }
    if (typeof row.location === 'string' && row.location) {
      let note: string | null = null
      if (row.preview_omitted === true) note = '此处省略工具预览'
      else if (row.matches_initial_preview === true) note = '携带已记录的初次预览'
      else if (row.matches_initial_preview === false) note = '此处使用了不同的预览版本'
      source.positions.push({ location: row.location, note })
    } else if (row.reason === 'not_observed_on_wire') {
      source.omission = '实际请求中未找到此工具结果'
    } else if (row.reason === 'uninspectable_model_input') {
      source.omission = '工具结果在请求中的位置无法核对'
    }
    sources.set(row.action_call_id, source)
  }
  return [...sources.values()]
}

export function conclusionToolBudgetId(data: Record<string, unknown> | null): string | null {
  return evidencePayloadId(evidenceRecord(data?.tool_conclusion_input)?.tool_budget_payload_id)
}
