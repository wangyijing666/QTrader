import { computed, onScopeDispose, ref } from 'vue'
import type { Ref } from 'vue'
import { defineStore } from 'pinia'
import { getAccountHealth, getAsset, getPortfolioSummary, getTodayOrders, getTodayDeals } from '@/api/account'
import type { Asset, PortfolioSummary, Position, TradeActivityResponse, TradeActivityState, TradeDeal, TradeOrder } from '@/types'

export const useHoldingsStore = defineStore('holdings', () => {
  // state
  const asset = ref<Asset | null>(null)
  const summary = ref<PortfolioSummary | null>(null)
  const positions = ref<Position[]>([])
  const ordersActivity = ref<TradeActivityState<TradeOrder>>({ status: 'idle' })
  const dealsActivity = ref<TradeActivityState<TradeDeal>>({ status: 'idle' })
  const loading = ref(false)
  const accountVersion = ref(0)
  const connectionError = ref('')
  const assetError = ref('')
  const portfolioError = ref('')
  const error = computed(() => connectionError.value || portfolioError.value || assetError.value)
  let loadRequest = 0
  let assetRequest = 0
  let portfolioRequest = 0
  let activityRequest = 0
  let sourceRevision = ''

  function clearAccount(): void {
    ++assetRequest
    ++portfolioRequest
    ++activityRequest
    asset.value = null
    summary.value = null
    positions.value = []
    ordersActivity.value = { status: 'idle' }
    dealsActivity.value = { status: 'idle' }
    connectionError.value = assetError.value = portfolioError.value = ''
  }

  // 同源标签页只传递失效通知，绝不在浏览器存储中保存资金账号或资产。
  const channel = typeof window.BroadcastChannel === 'function'
    ? new window.BroadcastChannel('qtrader.account') : null
  if (channel) {
    channel.onmessage = () => resetAccount(false)
    onScopeDispose(() => channel.close())
  }

  function resetAccount(notify = true): void {
    sourceRevision = ''
    ++loadRequest
    loading.value = false
    clearAccount()
    accountVersion.value++
    if (notify) channel?.postMessage('invalidate')
  }

  /** 用服务端确认的来源版本核对跨接口数据，发生切换时整页重新读取。 */
  function verifyAccountRevision(revision: unknown): boolean {
    if (typeof revision !== 'string' || !revision.trim()) throw new Error('无法核实返回数据的账户归属')
    if (sourceRevision && sourceRevision !== revision) {
      resetAccount(false)
      return false
    }
    sourceRevision = revision
    return true
  }

  async function fetchAsset(): Promise<void> {
    const request = ++assetRequest
    try {
      const r = await getAsset()
      if (request !== assetRequest) return
      if (r.code !== 200 || !r.data) {
        asset.value = null
        assetError.value = '需连接 QMT 才能查看账户'
        return
      }
      if (!verifyAccountRevision(r.account_revision)) return
      assetError.value = ''
      asset.value = r.data
    } catch (e: any) {
      if (request !== assetRequest) return
      asset.value = null
      assetError.value = e.response?.data?.msg || e.message || '获取资产失败'
    }
  }

  async function fetchPortfolio(refresh = false): Promise<void> {
    const request = ++portfolioRequest
    try {
      const r = await getPortfolioSummary(refresh)
      if (request !== portfolioRequest) return
      if (r.code !== 200 || !r.data) throw new Error(r.msg || '需连接 QMT 才能查看账户')
      if (!verifyAccountRevision(r.account_revision)) return
      connectionError.value = portfolioError.value = ''
      summary.value = r.data
      positions.value = r.data.positions_ok === false ? [] : r.data.positions || []
    } catch (e: any) {
      if (request !== portfolioRequest) return
      if (refresh) {
        ++assetRequest
        asset.value = null
      }
      summary.value = null
      positions.value = []
      portfolioError.value = e.response?.data?.msg || e.message || '获取持仓失败'
    }
  }

  async function readTradeActivity<T>(
    state: Ref<TradeActivityState<T>>,
    read: () => Promise<TradeActivityResponse<T>>,
    unavailable: string,
  ): Promise<void> {
    const request = activityRequest
    state.value = { status: 'loading' }
    try {
      const r = await read()
      if (request !== activityRequest) return
      if (r.code === 200 && Array.isArray(r.data) && r.source === 'qmt_shared' && r.trade_date && r.read_at) {
        if (!verifyAccountRevision(r.account_revision)) return
        state.value = { status: 'ready', rows: r.data, trade_date: r.trade_date, read_at: r.read_at }
      } else {
        state.value = { status: 'unavailable', message: r.msg || unavailable }
      }
    } catch (e: any) {
      if (request !== activityRequest) return
      state.value = { status: 'unavailable', message: e.response?.data?.msg || e.message || unavailable }
    }
  }

  async function fetchTradeActivity(): Promise<void> {
    if ([ordersActivity.value, dealsActivity.value].some(item => item.status === 'loading')) return
    await Promise.all([
      readTradeActivity(ordersActivity, getTodayOrders, '今日委托记录不可用，请检查 QMT 账户和连接。'),
      readTradeActivity(dealsActivity, getTodayDeals, '今日成交记录不可用，请检查 QMT 账户和连接。'),
    ])
  }

  async function loadHoldings(): Promise<void> {
    const request = ++loadRequest
    loading.value = true
    clearAccount()
    try {
      const health = await getAccountHealth()
      if (request !== loadRequest) return
      if (health.code !== 200) throw new Error(health.msg || '无法核实 QMT 连接状态')
      if (health.data?.connected !== true || health.data.disabled) {
        throw new Error(health.data?.disabled ? 'QMT 已手动停用' : '需连接 QMT 才能查看账户')
      }
      await Promise.all([fetchAsset(), fetchPortfolio()])
      if (request === loadRequest) void fetchTradeActivity()
    } catch (e: any) {
      if (request !== loadRequest) return
      connectionError.value = e.response?.data?.msg || e.message || '加载持仓失败'
      ordersActivity.value = { status: 'unavailable', message: '连接 QMT 后可查询今日委托。' }
      dealsActivity.value = { status: 'unavailable', message: '连接 QMT 后可查询今日成交。' }
    } finally {
      if (request === loadRequest) loading.value = false
    }
  }

  return {
    accountVersion,
    resetAccount,
    verifyAccountRevision,
    asset,
    summary,
    positions,
    ordersActivity,
    dealsActivity,
    loading,
    error,
    fetchAsset,
    fetchPortfolio,
    fetchTradeActivity,
    loadHoldings,
  }
})
