/**
 * 全局操作状态管理
 *
 * 管理所有后台操作的状态显示（AI 工具、定时任务、前端操作）。
 * StatusBar 组件读取此 store 渲染底部任务栏。
 *
 * 行为规则（36-SPEC）：
 * - 完成：3 秒后主栏变回空闲，但历史记录保留
 * - 重试：展示后端已派发的工具重试事件
 * - 多任务：用 | 分隔显示所有正在执行的操作
 */
import { defineStore } from 'pinia'
import { ref, computed } from 'vue'

export interface Operation {
  id: string
  message: string
  status: 'running' | 'completed' | 'failed'
  timestamp: number
  /** 来源标识：ai / task / ui */
  source: 'ai' | 'task' | 'ui'
  /** 分组标签（用于聚合显示，如 'market'） */
  group?: string
  /** 分组内标题（如 '大盘概览'、'市场情绪'） */
  groupTitle?: string
}

let _idCounter = 0

/** 完成后主栏变空闲的延迟（毫秒） */
const COMPLETED_CLEAR_DELAY = 3000

export const useOperationStore = defineStore('operation', () => {
  const operations = ref<Operation[]>([])
  const expanded = ref(false)
  /** 主栏当前显示的操作（3 秒后清空，但操作仍留在历史中） */
  const displayOp = ref<Operation | null>(null)
  /** 清除 displayOp 的定时器 */
  let _displayTimer: ReturnType<typeof setTimeout> | null = null

  /** 主栏当前显示状态：正在执行的操作，或 3 秒内的最近完成/失败操作 */
  const current = computed(() => {
    return displayOp.value
  })

  /** 正在运行的操作数 */
  const runningCount = computed(() => {
    return operations.value.filter(op => op.status === 'running').length
  })

  /** 最近 N 条历史（不含正在运行的） */
  const recentHistory = computed(() => {
    return operations.value.slice(-20)
  })

  /**
   * 按分组聚合操作状态
   * 返回格式：{ group: { total, running, completed, failed, items: [] } }
   */
  const groupedOperations = computed(() => {
    const groups: Record<string, {
      total: number
      running: number
      completed: number
      failed: number
      items: Operation[]
    }> = {}

    // 只聚合正在运行的操作（不显示已完成的历史操作）
    const runningOps = operations.value.filter(op =>
      op.status === 'running' && op.group
    )

    for (const op of runningOps) {
      if (!op.group) continue

      if (!groups[op.group]) {
        groups[op.group] = {
          total: 0,
          running: 0,
          completed: 0,
          failed: 0,
          items: [],
        }
      }

      const g = groups[op.group]
      g.total++
      g.running++
      g.items.push(op)
    }

    return groups
  })

  /** 调度 3 秒后主栏变回空闲 */
  function scheduleDisplayClear() {
    if (_displayTimer) clearTimeout(_displayTimer)
    _displayTimer = setTimeout(() => {
      displayOp.value = null
    }, COMPLETED_CLEAR_DELAY)
  }

  /**
   * 开始一个操作
   * @param message 操作描述
   * @param source 来源标识
   * @param group 分组标签（可选，用于聚合显示）
   * @param groupTitle 分组内标题（可选，如'大盘概览'）
   * @returns 操作 ID，用于后续 update
   */
  function start(message: string, source: Operation['source'] = 'ui', group?: string, groupTitle?: string): string {
    const id = `op_${++_idCounter}_${Date.now()}`
    const op: Operation = {
      id,
      message,
      status: 'running',
      timestamp: Date.now(),
      source,
      group,
      groupTitle,
    }
    operations.value.push(op)
    displayOp.value = op  // 主栏立即显示
    // 保持最近 50 条
    if (operations.value.length > 50) {
      operations.value = operations.value.slice(-50)
    }
    return id
  }

  /** 标记操作完成 */
  function complete(id: string, message?: string) {
    const op = operations.value.find(o => o.id === id)
    if (op) {
      op.status = 'completed'
      if (message) op.message = message
      op.timestamp = Date.now()
      displayOp.value = op  // 主栏显示完成状态
      scheduleDisplayClear()  // 3 秒后变回空闲
    }
  }

  /** 标记操作失败 */
  function fail(id: string, message?: string) {
    const op = operations.value.find(o => o.id === id)
    if (op) {
      op.status = 'failed'
      if (message) op.message = message
      op.timestamp = Date.now()
      displayOp.value = op  // 主栏显示失败状态
      scheduleDisplayClear()
    }
  }

  /** 更新操作进度（显示当前步骤） */
  function updateProgress(id: string, step: string, detail: string = '') {
    const op = operations.value.find(o => o.id === id)
    if (op) {
      op.message = detail ? `${step} - ${detail}` : step
      op.timestamp = Date.now()
      displayOp.value = op  // 主栏显示最新进度
    }
  }

  /** 快捷方法：执行一个操作并自动完成 */
  async function run<T>(
    message: string,
    fn: () => Promise<T>,
    source: Operation['source'] = 'ui',
  ): Promise<T> {
    const id = start(message, source)
    try {
      const result = await fn()
      complete(id)
      return result
    } catch (e: any) {
      fail(id, `${message} 失败: ${e.message || e}`)
      throw e
    }
  }

  /** 切换展开/折叠 */
  function toggleExpand() {
    expanded.value = !expanded.value
  }

  /** 清除已完成的历史 */
  function clearHistory() {
    operations.value = operations.value.filter(op => op.status === 'running')
    displayOp.value = null
    if (_displayTimer) clearTimeout(_displayTimer)
  }

  return {
    operations, expanded, current, runningCount, recentHistory, displayOp,
    groupedOperations,
    start, complete, fail, updateProgress, run, toggleExpand, clearHistory,
  }
})
