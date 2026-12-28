import { ref } from 'vue'
import { defineStore } from 'pinia'
import { getQuote, getIntraday, get5DayIntraday, getKline, getNews, getNewsRefreshStatus, triggerFetchNews, getReportConsensus, postReportCollect } from '@/api/market'
import type { NewsRefreshState } from '@/api/market'
import { marketWS } from '@/api/ws'
import { marketReadReason, marketStateName } from '@/utils/marketSource'
import type { Quote, IntradayData, FiveDayData, KlineData, NewsItem, ReportItem } from '@/types'

export type Indicator = 'ma' | 'boll' | 'macd' | 'rsi' | 'bias' | 'roc'

/** K 线周期映射: 前端 mode → 数据源 period */
export const PERIOD_MAP: Record<string, string> = {
  kline: '1d',
  week: '1w',
  month: '1M',
  quarter: '1Q',
  year: '1Y',
}

/** 各 K 线周期的建议数据根数 */
export const PERIOD_COUNT: Record<string, number> = {
  kline: 240,
  week: 104,   // 近 2 年
  month: 60,    // 近 5 年
  quarter: 40,  // 近 10 年
  year: 20,     // 近 20 年
}

export const useMarketStore = defineStore('market', () => {
  const code = ref('')
  const quote = ref<Quote | null>(null)
  const quoteIssue = ref('')
  const intraday = ref<IntradayData | null>(null)
  const intradayIssue = ref('')
  const fiveDay = ref<FiveDayData | null>(null)
  const fiveDayIssue = ref('')
  const fiveDayLoading = ref(false)
  const kline = ref<KlineData | null>(null)
  const klineIssue = ref('')
  const klineLoading = ref(false)
  const klinePeriod = ref('1d')  // 当前缓存的 K 线周期
  const indicator = ref<Indicator>('ma')
  const loading = ref(false)
  const error = ref('')

  // 新闻状态
  const newsItems = ref<NewsItem[]>([])
  const newsTotal = ref(0)
  const newsPage = ref(1)
  const newsLoading = ref(false)
  const newsRefreshing = ref(false)
  const newsRefresh = ref<NewsRefreshState | null>(null)

  // 研报状态
  const reportItems = ref<ReportItem[]>([])
  const reportTotal = ref(0)
  const reportPage = ref(1)
  const reportPageSize = ref(10)
  const reportRatingDist = ref<{ label: string; count: number; pct: number }[]>([])
  const reportLoading = ref(false)
  const reportError = ref('')
  const reportCollecting = ref(false)  // 后台按需采集进行中

  // 加载序号：防止快速切换股票时旧请求晚返回覆盖新数据
  let detailSeq = 0
  let quoteSeq = 0
  let intradaySeq = 0
  let fiveDaySeq = 0
  let klineSeq = 0
  let newsSeq = 0
  let newsStockCode = ''
  let reportSeq = 0

  /** 分时数据完整性校验：完整渲染需要全字段，防"仅价格"缓存/推送污染页面 */
  function isCompleteIntraday(d: any): boolean {
    return !!d && Array.isArray(d.times) && Array.isArray(d.prices) &&
      Array.isArray(d.avg_prices) && Array.isArray(d.volumes) && Array.isArray(d.amounts)
  }

  async function fetchQuote(stockCode: string, seq = detailSeq) {
    const request = ++quoteSeq
    error.value = ''
    try {
      const r = await getQuote(stockCode)
      if (seq !== detailSeq || request !== quoteSeq) return
      if (r.code === 200 && r.data?.code === stockCode && Number.isFinite(r.data.last_price)) {
        quote.value = r.data
        quoteIssue.value = ''
        code.value = stockCode
      } else {
        quote.value = null
        quoteIssue.value = r.msg || (r.data ? '无法核实报价标的或价格' : '暂无可用报价')
      }
    } catch (e: any) {
      if (seq === detailSeq && request === quoteSeq) error.value = e.response?.data?.msg || e.message || '获取行情失败'
    }
  }

  // ── 分时数据缓存（增量更新，避免每次进入页面重新加载） ──
  const intradayCache = ref<Map<string, { data: IntradayData; timestamp: number }>>(new Map())
  const INTRADAY_CACHE_TTL = 300000  // 5 分钟缓存

  function showIntradayIssue(stockCode: string, day: string | null | undefined,
                             status: string | undefined, message: string) {
    const shown = intraday.value
    const shownDay = shown?.trade_date?.replace(/-/g, '')
    const targetDay = day?.replace(/-/g, '')
    if (shownDay && targetDay && targetDay < shownDay) return
    if (status === 'suspended' || shown?.code !== stockCode || (shownDay && targetDay && shownDay !== targetDay)) {
      intraday.value = null
    }
    intradayCache.value.delete(stockCode)
    intradayIssue.value = status === 'suspended' ? `${day ?? '当日'}已核验停牌` : message
  }

  async function fetchIntraday(stockCode: string, seq = detailSeq, force = false) {
    const request = ++intradaySeq
    intradayIssue.value = ''

    // 1. 检查缓存（5 分钟内直接使用，避免重新查询；force=true 跳过缓存）
    const cached = intradayCache.value.get(stockCode)
    if (!force && cached && Date.now() - cached.timestamp < INTRADAY_CACHE_TTL) {
      intraday.value = cached.data
      intradayIssue.value = ''
      code.value = stockCode
      return  // 缓存命中，不查询
    }

    // 2. 缓存未命中，查询完整数据
    try {
      const r = await getIntraday(stockCode)
      if (seq !== detailSeq || request !== intradaySeq) return
      if (r.code === 200 && r.data?.code === stockCode && isCompleteIntraday(r.data)) {
        intraday.value = r.data
        intradayIssue.value = ''
        code.value = stockCode
        intradayCache.value.set(stockCode, { data: r.data, timestamp: Date.now() })
        return
      }
      const day = r.quality?.trade_date
      const status = r.quality?.status
      const message = r.msg || (day ? `${day} 暂无可核验的分时数据` :
        r.data ? '无法核实分时标的或行情字段' : status ? marketStateName(status) : '')
      showIntradayIssue(stockCode, day, status, message)
    } catch (e: any) {
      if (seq === detailSeq && request === intradaySeq) {
        showIntradayIssue(stockCode, e.response?.data?.quality?.trade_date, e.response?.data?.quality?.status,
          e.response?.data?.msg || e.message || '获取分时数据失败')
      }
    }
  }

  async function fetchFiveDay(stockCode: string) {
    const seq = detailSeq
    const request = ++fiveDaySeq
    fiveDayIssue.value = ''
    fiveDayLoading.value = true
    try {
      const r = await get5DayIntraday(stockCode)
      if (seq !== detailSeq || request !== fiveDaySeq) return
      if (r.code !== 200) throw new Error(r.msg || '获取五日分时失败')
      if (r.data && (r.data.code !== stockCode || !Array.isArray(r.data.days))) {
        throw new Error('无法核实五日分时的标的或日期')
      }
      fiveDay.value = r.data?.days.length ? r.data : null
    } catch (e: any) {
      if (seq === detailSeq && request === fiveDaySeq) {
        fiveDayIssue.value = e.response?.data?.msg || e.message || '获取五日分时失败'
      }
    } finally {
      if (seq === detailSeq && request === fiveDaySeq) fiveDayLoading.value = false
    }
  }

  async function fetchKline(stockCode: string, count = 240, period = '1d', seq = detailSeq) {
    const request = ++klineSeq
    kline.value = null
    klineIssue.value = ''
    klineLoading.value = true
    try {
      const r = await getKline(stockCode, count, period)
      if (seq !== detailSeq || request !== klineSeq) return
      if (r.code !== 200) throw new Error(r.msg || '获取 K 线失败')
      if (!r.data) return
      if (r.data.code !== stockCode || r.data.period !== period || !Array.isArray(r.data.dates)) {
        throw new Error('无法核实 K 线标的或周期')
      }
      if (r.data.dates.length) {
        kline.value = r.data
        klinePeriod.value = period
      }
    } catch (e: any) {
      if (seq === detailSeq && request === klineSeq) {
        klineIssue.value = e.response?.data?.msg || e.message || '获取 K 线失败'
      }
    } finally {
      if (seq === detailSeq && request === klineSeq) klineLoading.value = false
    }
  }

  async function loadStockDetail(stockCode: string) {
    const seq = ++detailSeq
    loading.value = true
    error.value = ''
    if (code.value !== stockCode) {
      stopRealtime()
      intraday.value = null
      intradayIssue.value = ''
      clearFeeds()
    }
    code.value = stockCode
    quote.value = null
    quoteIssue.value = ''
    kline.value = null
    fiveDay.value = null
    fiveDayIssue.value = ''
    fiveDayLoading.value = false
    try {
      await Promise.all([
        fetchQuote(stockCode, seq),
        fetchIntraday(stockCode, seq),  // 会检查缓存，5 分钟内不重新查询
        fetchKline(stockCode, 240, '1d', seq),
      ])
    } finally {
      if (seq === detailSeq) loading.value = false
    }
  }

  function setIndicator(ind: Indicator) {
    indicator.value = ind
  }

  // ── 新闻相关 ──

  async function fetchNews(stockCode: string, page: number = 1, force = false) {
    if (page === 1) {
      if (newsStockCode === stockCode && (newsLoading.value || newsRefreshing.value)) return
      const seq = ++newsSeq
      // 切换股票：立即清空旧新闻列表，避免残留上一只股票
      if (newsStockCode !== stockCode) {
        newsStockCode = stockCode
        newsItems.value = []
        newsTotal.value = 0
        newsPage.value = 1
      }
      // 先展示已有记录；等待采集状态，而不是根据精析结果猜测采集是否完成。
      newsLoading.value = true
      newsRefreshing.value = true
      newsRefresh.value = null
      const readFirstPage = async () => {
        const r = await getNews(stockCode, 1, 10)
        if (r.code !== 200 || !r.data) throw new Error('新闻列表读取失败')
        if (seq === newsSeq && newsPage.value === 1) {
          newsItems.value = r.data.items
          newsTotal.value = r.data.total
        }
      }
      newsPage.value = 1
      try {
        await readFirstPage()
        if (seq !== newsSeq) return
        newsLoading.value = false
        let response = await triggerFetchNews(stockCode, force)
        let displayed = false
        for (let i = 0; i <= 30 && seq === newsSeq; i++) {
          if (response.code !== 200 || !response.data?.status) throw new Error('采集状态读取失败')
          const state = response.data
          newsRefresh.value = state
          const hasResults = state.status === 'completed' || state.status === 'partial'
          if (hasResults && (!displayed || !state.analyzing)) {
            await readFirstPage()
            displayed = true
          }
          if (seq !== newsSeq) return
          newsRefreshing.value = state.status === 'collecting'
          if (state.status !== 'collecting' && !(hasResults && state.analyzing)) return
          if (i === 30) return
          await new Promise(resolve => setTimeout(resolve, 2000))
          if (seq !== newsSeq) return
          response = await getNewsRefreshStatus(stockCode)
        }
      } catch {
        if (seq === newsSeq) newsRefresh.value = {
          status: 'failed', checked_at: newsRefresh.value?.checked_at ?? null, count: null, analyzing: false,
        }
      } finally {
        if (seq === newsSeq) newsLoading.value = false
        if (seq === newsSeq) newsRefreshing.value = false
      }
    } else {
      // 页面切换：替换当前列表（受 newsLoading 保护避免并发）
      const seq = newsSeq
      newsLoading.value = true
      try {
        const r = await getNews(stockCode, page, 10)
        if (r.code === 200 && r.data && seq === newsSeq) {
          newsItems.value = r.data.items
          newsTotal.value = r.data.total
          newsPage.value = page
        }
      } catch {
        // 静默失败
      } finally {
        if (seq === newsSeq) newsLoading.value = false
      }
    }
  }

  function switchNewsPage(page: number) {
    if (!newsLoading.value && code.value) {
      fetchNews(code.value, page)
    }
  }

  // ── 研报相关 ──

  async function fetchReport(stockCode: string, page = 1) {
    if (reportLoading.value || reportCollecting.value) return
    const seq = ++reportSeq
    reportLoading.value = true
    reportError.value = ''
    const update = (data: Awaited<ReturnType<typeof getReportConsensus>>['data']) => {
      reportItems.value = data.items
      reportTotal.value = data.total
      reportPage.value = data.page
      reportRatingDist.value = data.rating_dist || []
    }
    try {
      const r = await getReportConsensus(stockCode, page, reportPageSize.value)
      if (seq !== reportSeq) return
      if (r.code !== 200 || !Array.isArray(r.data?.items)) throw new Error(r.msg || '研报列表读取失败')
      update(r.data)
      if (r.data.total > 0 || page !== 1) return

      reportLoading.value = false
      reportCollecting.value = true
      const request = await postReportCollect(stockCode)
      if (seq !== reportSeq) return
      if (request.code !== 200) throw new Error(request.msg || '研报采集启动失败')
      for (let i = 0; i < 15; i++) {
        await new Promise(resolve => setTimeout(resolve, 2000))
        if (seq !== reportSeq) return
        const result = await getReportConsensus(stockCode, 1, reportPageSize.value)
        if (seq !== reportSeq) return
        if (result.code !== 200 || !Array.isArray(result.data?.items)) throw new Error(result.msg || '研报采集状态不可用')
        if (result.data.total > 0) {
          update(result.data)
          return
        }
      }
      reportError.value = '仍未读到研报，采集可能尚未完成，请稍后重试'
    } catch (e: any) {
      if (seq === reportSeq) reportError.value = e.response?.data?.msg || e.message || '研报读取失败'
    } finally {
      if (seq === reportSeq) {
        reportLoading.value = false
        reportCollecting.value = false
      }
    }
  }

  function switchReportPage(page: number) {
    if (!reportLoading.value && code.value && page >= 1 && page <= Math.ceil(reportTotal.value / reportPageSize.value)) {
      fetchReport(code.value, page)
    }
  }

  function clearFeeds() {
    ++newsSeq
    ++reportSeq
    newsStockCode = ''
    newsItems.value = []
    newsTotal.value = 0
    newsPage.value = 1
    newsLoading.value = false
    newsRefreshing.value = false
    newsRefresh.value = null
    reportItems.value = []
    reportTotal.value = 0
    reportPage.value = 1
    reportRatingDist.value = []
    reportLoading.value = false
    reportCollecting.value = false
    reportError.value = ''
  }

  function clear() {
    stopRealtime()
    ++detailSeq
    code.value = ''
    quote.value = null
    quoteIssue.value = ''
    intraday.value = null
    intradayIssue.value = ''
    fiveDay.value = null
    fiveDayIssue.value = ''
    fiveDayLoading.value = false
    kline.value = null
    klineIssue.value = ''
    klineLoading.value = false
    klinePeriod.value = '1d'
    indicator.value = 'ma'
    loading.value = false
    error.value = ''
    clearFeeds()
  }

  // ── 行情实时 WS 推送（spec 21）：订阅 intraday/quote，替代前端 30s 轮询 ──
  const realtimeCode = ref('')
  const realtimeOffs: Array<() => void> = []
  const realtimeOwner = Symbol('个股详情行情')

  /** 数据相同判断（后端已指纹去重，前端再兜底避免相同对象触发重绘闪烁） */
  function sameData(a: any, b: any): boolean {
    if (a === b) return true
    if (!a || !b) return false
    return JSON.stringify(a) === JSON.stringify(b)
  }

  function initRealtime(stockCode: string) {
    stopRealtime()
    realtimeCode.value = stockCode
    const seq = detailSeq
    marketWS.subscribe('intraday', [stockCode], realtimeOwner)
    marketWS.subscribe('quote', [stockCode], realtimeOwner)
    realtimeOffs.push(
      marketWS.on('intraday', (m: any) => {
        if (seq !== detailSeq || m.code !== stockCode || m.data?.code !== stockCode) return
        const currentDay = intraday.value?.trade_date?.replace(/-/g, '')
        const nextDay = m.data.trade_date?.replace(/-/g, '')
        if (currentDay && nextDay && nextDay < currentDay) return
        if (['missing', 'source_unavailable', 'suspended'].includes(m.data.status)) {
          ++intradaySeq
          const reason = marketReadReason(m.data.reason_code) || '分时数据暂不可用'
          const date = m.data.qmt_latest_available_date
          showIntradayIssue(stockCode, m.data.trade_date, m.data.status, date ? `${reason}，QMT 最近可用 ${date}` : reason)
          return
        }
        if (!isCompleteIntraday(m.data) || (currentDay && !nextDay)) return
        const data = m.data as IntradayData
        // 已到达的推送优先于此前发出的快照请求。
        ++intradaySeq
        intradayIssue.value = ''
        if (sameData(intraday.value, data)) {
          intradayCache.value.set(stockCode, { data, timestamp: Date.now() })
          return
        }
        intraday.value = data
        intradayIssue.value = ''
        intradayCache.value.set(stockCode, { data, timestamp: Date.now() })
      }),
      marketWS.on('quote', (m: any) => {
        if (seq !== detailSeq || m.code !== stockCode || !m.data) return
        if (m.data.code && m.data.code !== stockCode) return
        if (Number.isFinite(m.data.last_price)) {
          ++quoteSeq
          if (!sameData(quote.value, m.data)) quote.value = m.data
          quoteIssue.value = ''
        } else if (m.data.status === 'missing' || m.data.status === 'source_unavailable') {
          ++quoteSeq
          quote.value = null
          quoteIssue.value = marketReadReason(m.data.reason_code) || '暂无可用报价'
        }
      }),
    )
  }

  function stopRealtime() {
    realtimeOffs.splice(0).forEach((off) => off())
    if (realtimeCode.value) {
      marketWS.unsubscribe('intraday', realtimeOwner)
      marketWS.unsubscribe('quote', realtimeOwner)
      realtimeCode.value = ''
    }
  }

  return {
    code, quote, quoteIssue, intraday, intradayIssue, fiveDay, fiveDayIssue, fiveDayLoading,
    kline, klinePeriod, klineIssue, klineLoading, indicator, loading, error,
    newsItems, newsTotal, newsPage, newsLoading, newsRefreshing, newsRefresh,
    reportItems, reportTotal, reportPage, reportPageSize, reportRatingDist,
    reportLoading, reportCollecting, reportError,
    fetchQuote, fetchIntraday, fetchFiveDay, fetchKline, loadStockDetail,
    setIndicator, clear, fetchNews, switchNewsPage, fetchReport, switchReportPage,
    initRealtime, stopRealtime,
  }
})
