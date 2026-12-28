import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import {
  getSimSnapshot, getSimRoutes, type SimNavSaveError,
  addSimRoute, addSimCombo, toggleSimRoute, removeSimRoute,
  toggleSimGroup, removeSimGroup, recommendStrategies, getSimConditions,
  updateSimRouteStrategy, updateSimCombo, triggerReplay, getReplayStatus,
} from '@/api/sim'
import { marketWS } from '@/api/ws'
import type { ApiResponse, SimAccount, SimPosition, SimTrade, SimNav, SimRoute,
  SimStrategyRecommend, SimConditionsItem } from '@/types'

function checked<T>(result: ApiResponse<T>): T {
  if (result.code !== 200) throw new Error(result.msg || result.error || result.message || '模拟盘请求失败')
  return result.data
}

function replayResult(days: number, trades: number, errors: number) {
  return `回放完成：${days} 个交易日 / 成交 ${trades} 笔` + (errors ? `，有 ${errors} 项异常，结果不完整` : '')
}

/** 模拟盘 store：账户/持仓/流水/净值/清单 + WS 实时刷新（spec 64） */
export const useSimStore = defineStore('sim', () => {
  const account = ref<SimAccount | null>(null)
  const positions = ref<SimPosition[]>([])
  const trades = ref<SimTrade[]>([])
  const nav = ref<SimNav[]>([])
  const navSaveError = ref<SimNavSaveError | null>(null)
  const routes = ref<SimRoute[]>([])
  const loading = ref(false)
  const loadError = ref('')
  const refreshError = ref('')
  const error = computed(() => loadError.value || refreshError.value)
  const recoLoading = ref(false)
  const recoResult = ref<SimStrategyRecommend | null>(null)
  const recoError = ref('')
  const conditions = ref<SimConditionsItem[]>([])
  const conditionsError = ref('')
  const conditionsLoading = ref(false)
  const chartVersion = ref(0)
  const replaying = ref(false)
  const replayMsg = ref('')
  let replayVersion = 0
  let manualReplay = false
  let refreshVersion = 0
  let conditionVersion = 0

  /** 挂载或账本已切换，前一轮计算即使完成也不能再展示。 */
  function invalidateConditions(): void {
    ++conditionVersion
    conditions.value = []
    conditionsLoading.value = false
    conditionsError.value = ''
  }

  /** 一次读取同一时刻的完整账本，不能把重演前后的账户、流水与净值拼接。 */
  async function refreshLedger(includeRoutes: boolean, quiet = false) {
    const version = ++refreshVersion
    if (!quiet) loading.value = true
    try {
      const [snapshot, list] = await Promise.all([getSimSnapshot(), includeRoutes ? getSimRoutes() : null])
      if (version !== refreshVersion) return
      const ledger = checked(snapshot)
      const mounted = list ? checked(list).routes : routes.value
      if (!ledger?.account || ![ledger.positions, ledger.trades, ledger.nav, mounted].every(Array.isArray)) {
        throw new Error('模拟盘数据不完整，请重试')
      }
      account.value = ledger.account
      positions.value = ledger.positions
      // 轻量轮询内容不变时避免重复下载单股 500 笔成交和 1000 根日线。
      if (!quiet || JSON.stringify(trades.value) !== JSON.stringify(ledger.trades)) chartVersion.value++
      trades.value = ledger.trades
      nav.value = ledger.nav
      navSaveError.value = ledger.nav_save_error ?? null
      if (includeRoutes) {
        if (JSON.stringify(routes.value) !== JSON.stringify(mounted)) {
          routes.value = mounted
          invalidateConditions()
        }
        loadError.value = ''
      }
      refreshError.value = ''
    } catch (e: any) {
      if (version !== refreshVersion) return
      const error = quiet ? refreshError : loadError
      error.value = e.response?.data?.msg || e.message || '模拟盘刷新失败'
    } finally {
      if (!quiet && version === refreshVersion) loading.value = false
    }
  }

  function load() {
    return refreshLedger(true)
  }

  async function loadLight(includeRoutes = false) {
    if (!loading.value && !replaying.value) await refreshLedger(includeRoutes, true)
  }

  function beginReplay(message: string) {
    if (!replaying.value) {
      ++refreshVersion
      loading.value = false
      invalidateConditions()
    }
    replaying.value = true
    replayMsg.value = message
  }

  function handleAutoReplay(startDate: string | undefined, started: boolean | undefined) {
    if (startDate && started) {
      ++replayVersion
      beginReplay('正在回放…')
    } else {
      invalidateConditions()
      if (startDate && !replaying.value) {
        replayMsg.value = '挂载已保存，未确认启动回放。请稍后检查并点击「重新回放」。'
      }
    }
  }

  /** 新增独立挂载（股票 + 单策略），startDate 设了则后端自动历史重演 */
  async function addSingle(stockCode: string, strategyKey: string, startDate?: string,
                         risk: { priority?: number; max_position_pct?: number; stop_loss_pct?: number } = {}) {
    const result = checked(await addSimRoute({ stock_code: stockCode, strategy_key: strategyKey,
      start_date: startDate || undefined, ...risk }))
    handleAutoReplay(startDate, result.replay_started)
    if (!replaying.value) await load()
  }

  /** 新增组合挂载（股票 + 多策略共管一仓） */
  async function addCombo(stockCode: string, strategies: string[],
                          combine: 'or' | 'and', startDate?: string,
                          risk: { priority?: number; max_position_pct?: number; stop_loss_pct?: number } = {}) {
    const result = checked(await addSimCombo({ stock_code: stockCode, strategies, combine,
      start_date: startDate || undefined, ...risk }))
    handleAutoReplay(startDate, result.replay_started)
    if (!replaying.value) await load()
  }

  /** 手动历史重演（重置账本 + 逐日重放），完成后刷新 */
  async function replay(startDate?: string) {
    if (replaying.value) return
    ++replayVersion
    manualReplay = true
    beginReplay('正在准备回放…')
    try {
      const result = checked(await triggerReplay(startDate ? { start_date: startDate } : {}))
      replayMsg.value = replayResult(result.days, result.trades, result.errors.length)
      await load()
    } catch (e: any) {
      replayMsg.value = e.response?.data?.msg || e.message || '回放失败'
    } finally {
      manualReplay = false
      replaying.value = false
    }
  }

  /** 轮询后台自动回放进度；结束时刷新并给出结果 */
  async function pollReplay(): Promise<boolean> {
    if (manualReplay) return false
    const version = ++replayVersion
    try {
      const status = checked(await getReplayStatus())
      if (version !== replayVersion) return false
      if (typeof status?.running !== 'boolean') throw new Error('进度数据不完整')
      if (status.running) {
        beginReplay(status.total ? `回放进度 ${status.done} / ${status.total} 个交易日` : '正在准备回放…')
        return false
      }
      const wasRunning = replaying.value
      replaying.value = false
      if (status.error) {
        replayMsg.value = `回放失败：${status.error}`
      } else if (status.result) {
        const { days, trades, errors } = status.result
        replayMsg.value = replayResult(days, trades, errors)
      } else if (wasRunning) {
        replayMsg.value = '未取得本轮回放结果，请刷新核对账本。'
      }
      if (wasRunning) {
        await load()
        return true
      }
    } catch (e: any) {
      if (version === replayVersion) replayMsg.value = `回放状态查询失败：${e.response?.data?.msg || e.message}`
    }
    return false
  }

  /** 启停挂载项（组合作用于整组） */
  async function toggle(item: SimRoute, enabled: boolean) {
    if (item.mode === 'combo') checked(await toggleSimGroup(item.group_key, enabled))
    else checked(await toggleSimRoute(item.id, enabled))
    invalidateConditions()
    await load()
  }

  /** 删除挂载项（组合删整组） */
  async function remove(item: SimRoute) {
    if (item.mode === 'combo') checked(await removeSimGroup(item.group_key))
    else checked(await removeSimRoute(item.id))
    invalidateConditions()
    await load()
  }

  /** 修改挂载项策略（独立项换策略 key；组合项改策略集合/合并方式） */
  async function updateStrategy(item: SimRoute,
      payload: { strategyKey?: string; strategies?: string[]; combine?: 'or' | 'and' }) {
    if (item.mode === 'combo') {
      checked(await updateSimCombo(item.group_key, payload.strategies || [], payload.combine || 'or'))
    } else {
      checked(await updateSimRouteStrategy(item.id, payload.strategyKey || ''))
    }
    invalidateConditions()
    await load()
  }

  /** AI 策略推荐（对该股判别适合的内置策略，spec 67，仅展示） */
  async function recommend(stockCode: string) {
    if (recoLoading.value) return
    recoLoading.value = true
    recoError.value = ''
    recoResult.value = null
    try {
      recoResult.value = checked(await recommendStrategies(stockCode))
    } catch (e: any) {
      recoError.value = e.response?.data?.msg || e.message || '推荐失败'
    } finally {
      recoLoading.value = false
    }
  }

  /** 策略条件清单（各挂载项的策略条件 + 当前是否满足，spec 68） */
  async function loadConditions() {
    if (conditionsLoading.value || replaying.value) return
    const request = ++conditionVersion
    conditionsLoading.value = true
    try {
      const data = checked(await getSimConditions())
      if (request !== conditionVersion) return
      if (data?.error) throw new Error(data.error)
      if (!Array.isArray(data?.items)) throw new Error('策略条件数据不完整，请重新读取')
      conditions.value = data.items
      conditionsError.value = ''
    } catch (e: any) {
      if (request !== conditionVersion) return
      conditions.value = []
      conditionsError.value = e.response?.data?.msg || e.message || '条件查询失败'
    } finally {
      if (request === conditionVersion) conditionsLoading.value = false
    }
  }

  // ── 实时成交推送 ──
  let offWs: (() => void) | null = null
  function initRealtime() {
    if (offWs) return
    offWs = marketWS.on('sim_trade', () => { loadLight() })
  }
  function stopRealtime() {
    ++replayVersion
    if (offWs) { offWs(); offWs = null }
  }

  return {
    account, positions, trades, nav, navSaveError, routes, loading, error, chartVersion,
    recoLoading, recoResult, recoError, conditions, conditionsError, conditionsLoading,
    load, loadLight, addSingle, addCombo, toggle, remove, updateStrategy,
    recommend, loadConditions, initRealtime, stopRealtime,
    replaying, replayMsg, replay, pollReplay,
  }
})
